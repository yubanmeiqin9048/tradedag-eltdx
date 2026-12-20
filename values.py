from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Lock
from typing import Any
from uuid import uuid4

from app.plugin_api import Clock, Problem, Rejected, Security, Stamp, market_for

BEIJING = timezone(timedelta(hours=8))


class Cache[K, V]:
    """
    线程安全的按需淘汰缓存；用于按交易日缓存市场证券目录。
    """

    def __init__(
        self,
        capacity: int = 128,
        *,
        max_weight: int | None = None,
        weight: Callable[[V], int] | None = None,
    ) -> None:
        self._lock = Lock()
        self._values: OrderedDict[K, V] = OrderedDict()
        self._capacity = capacity
        self._max_weight = max_weight
        self._weight = weight or (lambda value: 1)
        self._total_weight = 0

    def get(self, key: K) -> V | None:
        """
        命中时提升使用次序，不改变已缓存数据内容。

        :param key: 缓存键。
        :return: 命中值或 None。
        """
        with self._lock:
            if key in self._values:
                self._values.move_to_end(key)
                return self._values[key]
            return None

    def put(self, key: K, value: V) -> None:
        """
        写入缓存并按条目数与权重上限淘汰最久未用项。

        :param key: 缓存键。
        :param value: 待缓存值。
        """
        with self._lock:
            if key in self._values:
                self._total_weight -= self._weight(self._values.pop(key))
            size = self._weight(value)
            if self._max_weight is not None and size > self._max_weight:
                return
            self._values[key] = value
            self._total_weight += size
            self._values.move_to_end(key)
            while len(self._values) > self._capacity or (
                self._max_weight is not None and self._total_weight > self._max_weight
            ):
                _, removed = self._values.popitem(last=False)
                self._total_weight -= self._weight(removed)


def is_index(security: Security) -> bool:
    """
    识别沪深主要指数与板块指数代码（沪市 `000xxx`/`880xxx`，深市 `399xxx`）。

    :param security: 目标证券身份。
    :return: 若为受支持的指数代码则返回 True。
    """
    code = security.code
    if not (isinstance(code, str) and len(code) == 6 and code.isascii() and code.isdigit()):
        return False
    if security.market == "SH":
        return code.startswith(("000", "880"))
    if security.market == "SZ":
        return code.startswith("399")
    return False


def symbol(security: Security) -> str:
    """
    核验沪深普通 A 股身份并生成 eltdx 代码格式（如 `sz000001`）。

    :param security: 目标证券身份。
    :return: eltdx 使用的小写市场前缀代码。
    :raises Rejected: 证券市场或代码不在沪深普通 A 股范围内时抛出 `unsupported`。
    """
    if market_for(security.code) != security.market:
        raise Rejected(Problem("unsupported", "不支持该证券市场或品种。", subject=security))
    return f"{security.market.lower()}{security.code}"


def market_symbol(security: Security) -> str:
    """
    核验沪深普通 A 股或受支持指数身份并生成 eltdx 代码格式（如 `sh000300`）。

    :param security: 目标证券或指数身份。
    :return: eltdx 使用的小写市场前缀代码。
    :raises Rejected: 不在沪深普通 A 股或指数范围内时抛出 `unsupported`。
    """
    if market_for(security.code) != security.market and not is_index(security):
        raise Rejected(Problem("unsupported", "不支持该证券市场或品种。", subject=security))
    return f"{security.market.lower()}{security.code}"


def check_identity(raw: Any, security: Security) -> None:
    """
    核对单证券响应的市场与代码；不符时抛出 ValueError，由请求槽统一脱敏为 `read_failed`。

    :param raw: 上游原始记录对象。
    :param security: 期望证券身份。
    :raises ValueError: 响应身份与目标证券不符时抛出。
    """
    if Security(raw.exchange.upper(), raw.code) != security:
        raise ValueError("证券身份不匹配。")


def number(value: Any, *, price: bool = False) -> Decimal | None:
    """
    转为十进制数；价格口径下零视为缺失，量额口径下零视为实际零。

    :param value: 原始数值或 None。
    :param price: 为真时将零值视为缺失返回 None。
    :return: 十进制数值或 None。
    """
    if value is None:
        return None
    result = Decimal(str(value))
    return None if price and not result else result


def make_stamp(clock: Clock, source_time: datetime | None = None, *, source: str = "eltdx") -> Stamp:
    """
    为单次独立成功响应生成采集依据，不猜测未提供的来源原始时刻。

    :param clock: 注入时钟，用于记录成功接收时点与北京交易自然日。
    :param source_time: 可选来源原始时刻，缺失时保持 None。
    :param source: 记录在 `Stamp.source` 中的插件标识。
    :return: 新建采集依据。
    """
    now = clock.now()
    return Stamp(uuid4().hex, now, source_time, now.astimezone(BEIJING).date(), source)
