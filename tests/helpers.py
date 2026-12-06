"""
Eltdx 插件测试共用离线替身时钟、证券样例与插件加载辅助。
"""

import importlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as Row
from typing import Any
from unittest.mock import DEFAULT, Mock

from app.plugin_api import PluginContext, Security, load_plugin
from app.plugin_api.market import MARKET_CAPABILITY_ID, MarketCapability

BEIJING = timezone(timedelta(hours=8))
START = datetime(2026, 11, 20, 9, 30, tzinfo=BEIJING)
END = START + timedelta(minutes=1)
STOCK = Security("SZ", "000001")
PLUGIN_DIR = Path(__file__).resolve().parent.parent


class Clock:
    """
    可控测试时钟；同时推进墙钟与单调时钟秒数。
    """

    def __init__(self, at: datetime = START) -> None:
        self.at = at

    def now(self) -> datetime:
        """
        返回当前模拟墙钟时刻。
        """
        return self.at

    def monotonic(self) -> float:
        """
        返回相对起始时刻的单调秒数。
        """
        return (self.at - START).total_seconds()


def record(**fields: Any) -> Row:
    """
    构造默认 `sz000001` 的模拟 SDK 响应记录。
    """
    return Row(exchange="sz", code="000001", market_id=0, **fields)


def bar(at: datetime, close: float = 10) -> Row:
    """
    构造单根模拟 K 线记录。
    """
    return Row(
        time=at,
        open=10,
        high=15,
        low=6,
        close=close,
        volume_lots=0.1234,
        amount=520.01,
        last_close_price_milli=99000,
    )


def sdk() -> Mock:
    """
    构造覆盖快照、盘口与证券目录默认响应的离线 SDK 替身。
    """
    client = Mock()
    client.quotes.get_snapshots.return_value = [record(last_price=8.4, pre_close_price=8, open_price=8.08)]
    bids = [Row(price=8.4, volume=1.125), Row(price=0, volume=0), Row(price=8.38, volume=1)]
    client.quotes.get_depth.return_value = Row(records=[record(buy_levels=bids, sell_levels=[])])
    client.codes.list.return_value = [record(name="普通股", category="a_share")]
    client.codes.list.side_effect = lambda market, start=0, limit=1600: [] if start else DEFAULT
    return client


def open_capability(clock: Clock, client: Any) -> tuple[Any, MarketCapability]:
    """
    通过公开 `Plugin` 生命周期启动并返回 `(plugin, capability)`。
    """
    plugin_cls: Any = load_plugin(PLUGIN_DIR)
    plugin = plugin_cls({"endpoint": ""}, PluginContext(clock=clock), client=client)
    plugin.start()
    cap = plugin.capability(MARKET_CAPABILITY_ID)
    assert isinstance(cap, MarketCapability)
    return plugin, cap


def load_transport_module() -> ModuleType:
    """
    通过插件加载器导入 `transport` 子模块，避免将 `plugins/` 加入 `sys.path` 遮蔽第三方 `eltdx`。
    """
    plugin_cls = load_plugin(PLUGIN_DIR)
    package = plugin_cls.__module__.rsplit(".", 1)[0]
    return importlib.import_module(f"{package}.transport")
