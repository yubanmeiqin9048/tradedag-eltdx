import re
from collections.abc import Callable
from typing import Any

from tradedag_sdk import (
    ConfigField,
    ConfigValue,
    Plugin,
    PluginContext,
)

from .reader import (
    BelongBoardReader,
    EltdxMarketCapability,
    MacQuoteReader,
    native_belong_board_reader,
    native_mac_reader,
)
from .sources import EltdxSourcesCapability, native_board_reader
from .transport import ClientSession, RequestSlot, load_eltdx_errors, native_client

_ENDPOINT_PATTERN = re.compile(r"[a-zA-Z0-9.-]+:([0-9]{1,5})")
_BOARD_CODE_PATTERN = re.compile(r"[0-9]{6}")
PLUGIN_ID = "eltdx"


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
    def __init__(
        self,
        config: dict[str, ConfigValue],
        context: PluginContext,
        *,
        client: Any = None,
        client_factory: Callable[[], Any] | None = None,
        mac_reader: MacQuoteReader | None = None,
        belong_board_reader: BelongBoardReader | None = None,
    ) -> None:
        super().__init__(config, context)
        self._injected_client = client
        self._injected_client_factory = client_factory
        self._injected_mac_reader = mac_reader
        self._injected_belong_board_reader = belong_board_reader
        self._session: ClientSession | None = None
        self._slot: RequestSlot | None = None
        self._market: EltdxMarketCapability | None = None
        self._sources: EltdxSourcesCapability | None = None

    @classmethod
    def config_fields(cls) -> tuple[ConfigField, ...]:
        """
        声明可选行情服务器地址和选股来源板块代码。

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
            ConfigField(
                key="board_codes",
                label="选股板块代码",
                kind="text",
                description="可选，填写通达信六位板块代码，多个代码用逗号分隔",
                required=False,
                default="",
            ),
        )

    @classmethod
    def validate_config(cls, config: dict[str, ConfigValue]) -> dict[str, ConfigValue]:
        """
        校验行情地址和板块代码格式，归一化分隔符并去除重复代码。

        :param config: 已通过宿主基础类型校验的配置字典。
        :return: 归一化后的配置字典。
        :raises ValueError: 包含未声明字段或配置格式不合法时抛出。
        """
        if config.keys() - {"endpoint", "board_codes"}:
            raise ValueError("存在未声明的配置字段")
        endpoint = config.get("endpoint", "")
        if not isinstance(endpoint, str) or not _valid_endpoint(endpoint):
            raise ValueError("行情地址格式无效，须留空或填写 主机:端口")
        boards = config.get("board_codes", "")
        codes = (
            [code.strip() for code in re.split("[,，]", boards)] if isinstance(boards, str) and boards.strip() else []
        )
        if not isinstance(boards, str) or any(not _BOARD_CODE_PATTERN.fullmatch(code) for code in codes):
            raise ValueError("选股板块代码须为逗号分隔的六位数字代码")
        return {"endpoint": endpoint, "board_codes": ",".join(dict.fromkeys(codes))}

    def start(self) -> None:
        """
        惰性导入 SDK，构造托管客户端会话、共享请求槽和能力对象。重复调用幂等。
        """
        if self._sources is not None:
            return
        endpoint = str(self.config.get("endpoint", ""))
        use_native = self._injected_client is None and self._injected_client_factory is None
        errors = load_eltdx_errors(required=use_native)
        if self._injected_client_factory is not None:
            factory = self._injected_client_factory
            session = ClientSession(factory, initial=factory(), errors=errors, recyclable=True)
        elif self._injected_client is not None:
            injected = self._injected_client
            session = ClientSession(lambda: injected, initial=injected, errors=errors, recyclable=False)
        else:

            def build_native_client() -> Any:
                return native_client(endpoint)

            session = ClientSession(
                build_native_client,
                initial=build_native_client(),
                errors=errors,
                recyclable=True,
            )
        self._session = session
        clock = self.context.clock
        self._slot = RequestSlot(clock, errors=errors, session=session)
        mac_reader = native_mac_reader() if self._injected_mac_reader is None else self._injected_mac_reader
        belong_board_reader = (
            native_belong_board_reader()
            if self._injected_belong_board_reader is None
            else self._injected_belong_board_reader
        )
        self._market = EltdxMarketCapability(
            clock,
            source=PLUGIN_ID,
            errors=errors,
            slot=self._slot,
            mac_reader=mac_reader,
            belong_board_reader=belong_board_reader,
        )
        board_codes = str(self.config.get("board_codes", ""))
        boards = tuple(board_codes.split(",")) if board_codes else ()
        self._sources = EltdxSourcesCapability(
            clock,
            slot=self._slot,
            board_codes=boards,
            board_reader=native_board_reader() if boards else None,
        )

    def capability(self, capability_id: str) -> object | None:
        """
        按能力标识返回已启动的行情或选股来源对象。

        :param capability_id: 宿主请求的能力标识。
        :return: 能力对象，未启动或标识未知时返回 None。
        """
        if capability_id == "market":
            return self._market
        if capability_id == "sources":
            return self._sources
        return None

    def close(self) -> None:
        """
        排空内部请求槽工作线程并安全关闭托管客户端；重复调用安全幂等。
        """
        slot = self._slot
        session = self._session
        self._market = None
        self._sources = None
        self._slot = None
        self._session = None
        try:
            if slot is not None:
                slot.drain()
        finally:
            if session is not None:
                session.close()
