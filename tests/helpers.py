import importlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as Row
from typing import Any
from unittest.mock import DEFAULT, Mock

from tradedag_sdk import PluginContext, Security, load_plugin
from tradedag_sdk.market import MARKET_CAPABILITY_ID, MarketCapability

BEIJING = timezone(timedelta(hours=8))
START = datetime(2026, 11, 20, 9, 30, tzinfo=BEIJING)
END = START + timedelta(minutes=1)
STOCK = Security("SZ", "000001")
PLUGIN_DIR = Path(__file__).resolve().parent.parent


class Clock:
    def __init__(self, at: datetime = START) -> None:
        self.at = at

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return (self.at - START).total_seconds()


def record(**fields: Any) -> Row:
    return Row(exchange="sz", code="000001", market_id=0, **fields)


def bar(at: datetime, close: float = 10) -> Row:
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
    client = Mock()
    client.quotes.get_snapshots.return_value = [record(last_price=8.4, pre_close_price=8, open_price=8.08)]
    bids = [Row(price=8.4, volume=1.12), Row(price=0, volume=0), Row(price=8.38, volume=1)]
    client.quotes.get_depth.return_value = Row(records=[record(buy_levels=bids, sell_levels=[])])
    client.codes.list.return_value = [record(name="普通股", category="a_share")]
    client.codes.list.side_effect = lambda market, start=0, limit=1600: [] if start else DEFAULT
    client.limits.scan_special.return_value = []
    client.trades.history_batch.side_effect = lambda code, trading_date, start=0, count=1800: Row(
        exchange=code[:2],
        market_id=int(code.startswith("sh")),
        code=code[2:],
        start=start,
        request_count=count,
        count=0,
        trading_date=trading_date,
        price_base_raw_f32=None,
        column=lambda _name: (),
    )
    client.session.heartbeat.return_value = Row(server_date=START.date())
    return client


def open_capability(
    clock: Clock,
    client: Any = None,
    *,
    client_factory: Any = None,
    mac_reader: Any = None,
    belong_board_reader: Any = None,
) -> tuple[Any, MarketCapability]:
    plugin_cls: Any = load_plugin(PLUGIN_DIR).plugin_class
    kwargs: dict[str, Any] = {}
    if client is not None:
        kwargs["client"] = client
    if client_factory is not None:
        kwargs["client_factory"] = client_factory
    if mac_reader is not None:
        kwargs["mac_reader"] = mac_reader
    if belong_board_reader is not None:
        kwargs["belong_board_reader"] = belong_board_reader
    plugin = plugin_cls({"endpoint": ""}, PluginContext(clock=clock), **kwargs)
    plugin.start()
    cap = plugin.capability(MARKET_CAPABILITY_ID)
    assert isinstance(cap, MarketCapability)
    return plugin, cap


def load_transport_module() -> ModuleType:
    """
    通过插件加载器导入 `transport` 子模块，避免将 `plugins/` 加入 `sys.path` 遮蔽第三方 `eltdx`。
    """
    plugin_cls = load_plugin(PLUGIN_DIR).plugin_class
    package = plugin_cls.__module__.rsplit(".", 1)[0]
    return importlib.import_module(f"{package}.transport")
