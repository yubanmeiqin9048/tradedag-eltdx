from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

from tradedag_sdk import (
    Clock,
    Problem,
    Rejected,
    Security,
    Stamp,
    is_market_reference,
    market_for,
)

BEIJING = timezone(timedelta(hours=8))


def symbol(security: Security) -> str:
    if market_for(security.code) != security.market:
        raise Rejected(Problem("unsupported", "不支持该证券市场或品种。", subject=security))
    return f"{security.market.lower()}{security.code}"


def market_symbol(security: Security) -> str:
    if not is_market_reference(security):
        raise Rejected(Problem("unsupported", "不支持该证券市场或品种。", subject=security))
    return f"{security.market.lower()}{security.code}"


def check_identity(raw: Any, security: Security) -> None:
    if Security(raw.exchange.upper(), raw.code) != security:
        raise ValueError("证券身份不匹配。")


def number(value: Any, *, price: bool = False) -> Decimal | None:
    if value is None:
        return None
    result = Decimal(str(value))
    return None if price and not result else result


def make_stamp(clock: Clock, source_time: datetime | None = None, *, source: str = "eltdx") -> Stamp:
    now = clock.now()
    return Stamp(uuid4().hex, now, source_time, now.astimezone(BEIJING).date(), source)
