"""
Eltdx 行情插件容器（行情能力 v1）：构造阶段零副作用，在 `start()` 惰性导入 `eltdx` 并准备能力对象。
"""

import re
from typing import Any, ClassVar

from app.plugin_api import (
    FRAMEWORK_VERSION,
    ConfigField,
    ConfigValue,
    Plugin,
    PluginContext,
)
from app.plugin_api.market import MARKET_API_VERSION, MARKET_CAPABILITY_ID

from .reader import EltdxMarketCapability
from .transport import load_eltdx_errors, native_client

_ENDPOINT_PATTERN = re.compile(r"[a-zA-Z0-9.-]+:([0-9]{1,5})")


def _valid_endpoint(value: str) -> bool:
    if not value:
        return True
    if any(ord(char) < 32 for char in value) or any(char in value for char in "@?#"):
        return False
    if " " in value or value != value.strip():
        return False
    match = _ENDPOINT_PATTERN.fullmatch(value)
    return bool(match and 0 < int(match[1]) < 65536)


class EltdxPlugin(Plugin):
    """
    Eltdx 源码目录插件容器；分离插件生命周期与 `EltdxMarketCapability` 能力对象。
    """

    plugin_id: ClassVar[str] = "eltdx"
    name: ClassVar[str] = "Eltdx 行情"
    version: ClassVar[str] = "1.0.0"
    framework_version: ClassVar[int] = FRAMEWORK_VERSION
    capabilities: ClassVar[dict[str, int]] = {MARKET_CAPABILITY_ID: MARKET_API_VERSION}
    dependencies: ClassVar[tuple[str, ...]] = ("eltdx>=3.3.5,<4",)

    def __init__(
        self,
        config: dict[str, ConfigValue],
        context: PluginContext,
        *,
        client: Any = None,
    ) -> None:
        super().__init__(config, context)
        self._injected_client = client
        self._client: Any = None
        self._market: EltdxMarketCapability | None = None

    @classmethod
    def config_fields(cls) -> tuple[ConfigField, ...]:
        """
        声明可选行情服务器地址字段；留空时使用 `eltdx` SDK 默认主机列表。

        :return: 有序配置字段元组。
        """
        return (
            ConfigField(
                key="endpoint",
                label="行情地址",
                kind="text",
                description="可选，格式为 主机:端口；留空时使用 eltdx SDK 默认主机列表",
                required=False,
                default="",
            ),
        )

    @classmethod
    def validate_config(cls, config: dict[str, ConfigValue]) -> dict[str, ConfigValue]:
        """
        校验可选行情服务器地址格式，不建立网络连接，也不在异常中回显配置值。

        :param config: 已通过宿主基础类型校验的配置字典。
        :return: 归一化后的配置字典。
        :raises ValueError: 包含未声明字段或地址格式不合法时抛出。
        """
        if set(config.keys()) - {"endpoint"}:
            raise ValueError("存在未声明的配置字段")
        endpoint = config.get("endpoint", "")
        if not isinstance(endpoint, str) or not _valid_endpoint(endpoint):
            raise ValueError("行情地址格式无效，须留空或填写 主机:端口")
        return {"endpoint": endpoint}

    def start(self) -> None:
        """
        惰性导入 `eltdx` 并构造同步行情客户端与 `EltdxMarketCapability`；重复调用幂等。
        """
        if self._market is not None:
            return
        endpoint = str(self.config.get("endpoint", ""))
        if self._injected_client is not None:
            client = self._injected_client
            errors = load_eltdx_errors(required=False)
        else:
            client = native_client(endpoint)
            errors = load_eltdx_errors(required=True)
        self._client = client
        self._market = EltdxMarketCapability(
            self.context.clock,
            client=client,
            source=self.plugin_id,
            errors=errors,
        )

    def capability(self, capability_id: str) -> object | None:
        """
        按能力标识返回行情能力对象；未启动或非行情能力返回 None。

        :param capability_id: 宿主请求的能力标识。
        :return: `EltdxMarketCapability` 实例或 None。
        """
        if capability_id == MARKET_CAPABILITY_ID:
            return self._market
        return None

    def close(self) -> None:
        """
        排空内部请求槽工作线程并关闭底层客户端；重复调用安全幂等。
        """
        market = self._market
        client = self._client
        self._market = None
        self._client = None
        try:
            if market is not None:
                market.drain()
        finally:
            if client is not None and hasattr(client, "close"):
                client.close()
