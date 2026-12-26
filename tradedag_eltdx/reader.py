import math
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import cycle
from typing import Any, Literal

from app.plugin_api import (
    Bar,
    BookLevel,
    CapitalChanges,
    Clock,
    CorporateAction,
    HistoricalDailyBar,
    HistoricalDailyBars,
    HistoricalDayFacts,
    HistoricalIntraday,
    HistoricalMinuteBar,
    HistoricalTradeKind,
    HistoricalTrades,
    HistoricalTradeSide,
    HistoricalTradeTick,
    History,
    InputSpec,
    LimitEvent,
    LimitEvents,
    Problem,
    Quote,
    Rejected,
    Security,
    SecurityFacts,
    Stamp,
    is_etf_security,
    is_index_security,
    is_ordinary_stock,
    market_for,
    price_tick,
)
from app.plugin_api.market import AuctionResult, AuctionSession, DragonBoard, MarketCapability, StopSignal

from .transport import Budget, EltdxErrorTypes, RequestSlot
from .values import BEIJING, check_identity, make_stamp, market_symbol, number, symbol

type Prices = tuple[Decimal | None, Decimal | None]
type MacQuoteReader = Callable[[tuple[Security, ...], tuple[str, ...], Budget], dict[Security, dict[str, Any]]]
type BelongBoardReader = Callable[[tuple[Security, ...], Budget], dict[Security, frozenset[str]]]


@dataclass(frozen=True)
class _DirectoryInfo:
    name: str | None
    ordinary_a_share: bool | None
    exchange_traded_etf: bool | None


class _DirectoryInvalid(Exception):
    def __init__(self, problem: Problem) -> None:
        super().__init__(problem.message)
        self.problem = problem


def _validate_directory_row(security: Security, row: Any) -> None:
    if is_index_security(security):
        return
    multiple = getattr(row, "multiple", None)
    if multiple is not None and (type(multiple) is not int or multiple != 100):
        raise _DirectoryInvalid(Problem("read_failed", "证券目录每手数量倍率无效。", subject=security))
    decimal = getattr(row, "decimal", None)
    if decimal is not None:
        expected = 3 if is_etf_security(security) else 2
        if type(decimal) is not int or decimal != expected:
            raise _DirectoryInvalid(Problem("read_failed", "证券目录价格小数位与品种不符。", subject=security))


_FINANCE_FIELDS = {"circulating_shares", "total_shares", "listing_date"}
_DIRECTORY_INFO_FIELDS = {"name", "ordinary_a_share", "exchange_traded_etf", "t_plus_zero"}
_LIMIT_FIELDS = {"upper_limit", "lower_limit"}
_AUCTION_UNMATCHED_FIELDS = {"auction_unmatched_shares", "auction_unmatched_ratio"}
_OPEN_AUCTION_START_SECONDS = 9 * 3600 + 15 * 60
_OPEN_AUCTION_END_SECONDS = 9 * 3600 + 26 * 60
_ADJUST = {"none": "none", "forward": "qfq", "backward": "hfq"}
_CENT = Decimal("0.01")
_IOPV_QUANT = Decimal("0.0001")
_MAC_MARKETS: dict[str, int] = {"SZ": 0, "SH": 1}
_EXCHANGE_BY_ID: dict[int, Literal["SH", "SZ"]] = {0: "SZ", 1: "SH"}
_MAC_BATCH_SIZE = 80
_T0_TAG_BIT = 0x80000
_STAR_MARKET_CODE_PREFIX = "688"
_STAR_ETF_CODE_PREFIXES = ("588", "589")
_CHINEXT_CODE_PREFIXES = ("300", "301")
_CHINEXT_LIMIT_REFORM_DATE = date(2020, 8, 24)
_RISK_WARNING_LIMIT_REFORM_DATE = date(2026, 7, 6)
_RISK_WARNING_NAME_PREFIXES = ("ST", "*ST")
_UNPRICED_NAME_PREFIXES = ("N", "C", "S")
_SHARE_CHANGE_CATEGORIES = frozenset({2, 3, 5, 7, 8, 9, 10})
_ONE_MINUTE_MAX_PAGES = 30
_ONE_MINUTE_WINDOW_CALENDAR_DAYS = 90
_TRADE_PAGE_SIZE = 1800
_HISTORICAL_TRADES_MAX_PAGES = 100
_OPENING_MATCH_MINUTE = 9 * 60 + 25
_CLOSING_MATCH_MINUTE = 15 * 60
_AFTER_HOURS_START_MINUTE = 15 * 60 + 5
_AFTER_HOURS_END_MINUTE = 15 * 60 + 30
_AUCTION_SNAPSHOT_STATUS = 8
_AFTER_HOURS_FIXED_STATUS = 5


def _indexed(records: Any) -> dict[Security, Any]:
    return {Security(raw.exchange.upper(), raw.code): raw for raw in records}


def _missing(security: Security) -> Problem:
    return Problem("missing_input", "来源未返回该证券的数据。", subject=security)


def _limit_read_problems(security: Security) -> list[Problem]:
    return [
        Problem("read_failed", "涨跌停边界读取失败。", subject=security, field=field)
        for field in ("upper_limit", "lower_limit")
    ]


def _auction_unmatched_read_problems(security: Security, requested: set[str]) -> list[Problem]:
    return [
        Problem("read_failed", "开盘集合竞价未匹配数据读取失败。", subject=security, field=field)
        for field in ("auction_unmatched_shares", "auction_unmatched_ratio")
        if field in requested
    ]


def _index_facts(security: Security, stamp: Stamp) -> SecurityFacts:
    return SecurityFacts(
        security,
        stamp,
        False,
        False,
        None,
        exchange_traded_etf=False,
        t_plus_zero=None,
    )


def _one(records: Any, security: Security) -> Any:
    if len(records) == 0:
        raise Rejected(_missing(security))
    check_identity(records[0], security)
    return records[0]


def _levels(rows: Any) -> tuple[BookLevel, ...]:
    result = []
    for rank, row in enumerate(rows[:5], 1):
        price = number(row.price, price=True)
        lots = number(row.volume)
        if price is None and lots == 0:
            continue
        if price is None or not price.is_finite() or price <= 0 or lots is None or not lots.is_finite() or lots < 0:
            raise ValueError("档位价量不完整。")
        shares = lots * 100
        if shares != shares.to_integral_value():
            raise ValueError("盘口数量必须为整数股。")
        result.append(BookLevel(rank, price, shares))
    return tuple(result)


def _quantize(value: Decimal, tick: Decimal) -> Decimal:
    return value.quantize(tick, ROUND_HALF_UP)


def _parse_finite_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = Decimal(text)
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    return None


def _parse_positive_decimal(value: Any, quantum: Decimal) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    if not decimal_value.is_finite() or decimal_value <= 0:
        return None
    quantized = _quantize(decimal_value, quantum)
    return quantized if quantized > 0 else None


def _non_negative_decimal(value: Any) -> Decimal:
    parsed = number(value)
    if parsed is None or not parsed.is_finite() or parsed < 0:
        raise ValueError("除权除息字段必须为非负有限数值。")
    return parsed


def _optional_positive_decimal(value: Any) -> Decimal | None:
    parsed = number(value)
    if parsed is None:
        return None
    if not parsed.is_finite() or parsed < 0:
        raise ValueError("股本变动字段不能为负或非有限数值。")
    return parsed if parsed > 0 else None


def _milli_price(milli: Any, fallback: Any, tick: Decimal) -> Decimal | None:
    if type(milli) is int:
        if milli <= 0:
            return None
        quantized = _quantize(Decimal(milli) / Decimal(1000), tick)
        return quantized if quantized > 0 else None
    return _parse_positive_decimal(fallback, tick)


def _bar_date(raw: Any) -> date:
    timestamp = raw.time
    if isinstance(timestamp, datetime):
        return timestamp.astimezone(BEIJING).date() if timestamp.tzinfo is not None else timestamp.date()
    raise ValueError("K 线记录缺少有效时间戳。")


def _historical_daily_bar(raw: Any, trading_date: date, tick: Decimal, *, index_mode: bool) -> HistoricalDailyBar:
    open_p = _milli_price(getattr(raw, "open_price_milli", None), getattr(raw, "open", None), tick)
    high_p = _milli_price(getattr(raw, "high_price_milli", None), getattr(raw, "high", None), tick)
    low_p = _milli_price(getattr(raw, "low_price_milli", None), getattr(raw, "low", None), tick)
    close_p = _milli_price(getattr(raw, "close_price_milli", None), getattr(raw, "close", None), tick)
    if open_p is None or high_p is None or low_p is None or close_p is None or low_p > high_p:
        raise ValueError("历史日线价格无效。")
    lots = number(getattr(raw, "volume_lots", None))
    if lots is not None and (not lots.is_finite() or lots < 0):
        raise ValueError("历史日线成交量无效。")
    volume_shares = None if index_mode or lots is None else lots * 100
    amount = number(getattr(raw, "amount", None))
    if amount is not None and (not amount.is_finite() or amount < 0):
        raise ValueError("历史日线成交额无效。")
    return HistoricalDailyBar(trading_date, open_p, high_p, low_p, close_p, volume_shares, amount)


def _historical_minute_bar(
    raw: Any,
    start: datetime,
    end: datetime,
    tick: Decimal,
    *,
    index_mode: bool,
) -> HistoricalMinuteBar:
    open_p = _milli_price(getattr(raw, "open_price_milli", None), getattr(raw, "open", None), tick)
    high_p = _milli_price(getattr(raw, "high_price_milli", None), getattr(raw, "high", None), tick)
    low_p = _milli_price(getattr(raw, "low_price_milli", None), getattr(raw, "low", None), tick)
    close_p = _milli_price(getattr(raw, "close_price_milli", None), getattr(raw, "close", None), tick)
    if open_p is None or high_p is None or low_p is None or close_p is None or low_p > high_p:
        raise ValueError("分钟 K 线价格无效。")
    lots = number(getattr(raw, "volume_lots", None))
    if lots is not None and (not lots.is_finite() or lots < 0):
        raise ValueError("分钟 K 线成交量无效。")
    volume_shares = None if index_mode or lots is None else lots * 100
    amount = number(getattr(raw, "amount", None))
    if amount is not None and (not amount.is_finite() or amount < 0):
        raise ValueError("分钟 K 线成交额无效。")
    return HistoricalMinuteBar(start, end, open_p, high_p, low_p, close_p, volume_shares, amount)


def _minute_point_interval(point: Any, trading_date: date) -> tuple[datetime, datetime]:
    label = getattr(point, "time_label", None)
    point_time = getattr(point, "time", None)
    if isinstance(label, str) and len(label) == 5 and label[2] == ":" and label[:2].isdigit() and label[3:].isdigit():
        hour, minute = int(label[:2]), int(label[3:])
        end = datetime(trading_date.year, trading_date.month, trading_date.day, hour, minute, tzinfo=BEIJING)
        if isinstance(point_time, datetime):
            local = (
                point_time.astimezone(BEIJING) if point_time.tzinfo is not None else point_time.replace(tzinfo=BEIJING)
            )
            if local.date() != trading_date or (local.hour, local.minute) != (hour, minute):
                raise ValueError("历史分时点位时间与交易日不符。")
    elif isinstance(point_time, datetime):
        local = point_time.astimezone(BEIJING) if point_time.tzinfo is not None else point_time.replace(tzinfo=BEIJING)
        if local.date() != trading_date:
            raise ValueError("历史分时点位日期与交易日不符。")
        end = local.replace(second=0, microsecond=0)
    else:
        raise ValueError("历史分时点位缺少有效时间。")
    start = end - timedelta(minutes=1)
    for session_start, session_end in ((time(9, 30), time(11, 30)), (time(13, 0), time(15, 0))):
        if datetime.combine(trading_date, session_start, BEIJING) <= start and end <= datetime.combine(
            trading_date, session_end, BEIJING
        ):
            return start, end
    raise ValueError("历史分时点位超出交易时段。")


def _trade_kind(time_minutes: int, status_raw: int) -> HistoricalTradeKind:
    if time_minutes == _OPENING_MATCH_MINUTE:
        return "opening_match"
    if status_raw == _AFTER_HOURS_FIXED_STATUS or _AFTER_HOURS_START_MINUTE <= time_minutes <= _AFTER_HOURS_END_MINUTE:
        return "after_hours_fixed"
    if time_minutes == _CLOSING_MATCH_MINUTE:
        return "closing_match"
    return "continuous"


def _trade_side(status_raw: int) -> HistoricalTradeSide:
    if status_raw == 0:
        return "buy"
    if status_raw == 1:
        return "sell"
    return "neutral"


def _decode_trade_batch_pages(pages: list[Any], trading_date: date, tick: Decimal) -> tuple[HistoricalTradeTick, ...]:
    ticks: list[HistoricalTradeTick] = []
    for page in reversed(pages):
        count = page.count
        time_minutes_col = page.column("time_minutes")
        price_acc_raw_col = page.column("price_acc_raw")
        volume_col = page.column("volume")
        status_raw_col = page.column("status_raw")
        event_kind_col = page.column("event_kind")
        if len(time_minutes_col) != count:
            raise ValueError("历史分笔列长度与页记录数不符。")
        for time_minutes, price_acc_raw, volume, status_raw, event_kind in zip(
            time_minutes_col,
            price_acc_raw_col,
            volume_col,
            status_raw_col,
            event_kind_col,
            strict=True,
        ):
            if (
                type(time_minutes) is not int
                or type(price_acc_raw) is not int
                or type(volume) is not int
                or type(status_raw) is not int
            ):
                raise ValueError("历史分笔字段类型无效。")
            if status_raw == _AUCTION_SNAPSHOT_STATUS or event_kind == "auction_snapshot":
                continue
            if not 0 <= time_minutes < 1440:
                raise ValueError("历史分笔时间超出当日范围。")
            if price_acc_raw <= 0:
                raise ValueError("历史分笔成交价无效。")
            if volume < 0:
                raise ValueError("历史分笔成交量无效。")
            hour, minute = divmod(time_minutes, 60)
            timestamp = datetime(trading_date.year, trading_date.month, trading_date.day, hour, minute, tzinfo=BEIJING)
            ticks.append(
                HistoricalTradeTick(
                    index=len(ticks),
                    timestamp=timestamp,
                    price=Decimal(price_acc_raw) * tick,
                    shares=volume * 100,
                    side=_trade_side(status_raw),
                    kind=_trade_kind(time_minutes, status_raw),
                )
            )
    return tuple(ticks)


def _ratio(security: Security, name: str | None, ordinary: bool | None, day: date, *, historical: bool) -> int | None:
    """
    按目标日适用的板块规则取百分比。主板风险警示比例统一前，当前简称不能证明历史风险状态。
    """
    label = (name or "").strip().upper()
    risk = label.startswith(_RISK_WARNING_NAME_PREFIXES)
    if ordinary is not True or not label or "退" in label or (not risk and label.startswith(_UNPRICED_NAME_PREFIXES)):
        return None
    if security.code.startswith(_STAR_MARKET_CODE_PREFIX):
        return 20
    if security.code.startswith(_CHINEXT_CODE_PREFIXES):
        return 20 if day >= _CHINEXT_LIMIT_REFORM_DATE else None
    if day < _RISK_WARNING_LIMIT_REFORM_DATE:
        if historical:
            return None
        return 5 if risk else 10
    return 10


def _etf_ratio(security: Security, name: str | None, etf: bool | None) -> int | None:
    label = (name or "").strip().upper()
    if etf is not True or not label or "退" in label or label.startswith(_UNPRICED_NAME_PREFIXES):
        return None
    if security.market == "SH" and security.code.startswith(_STAR_ETF_CODE_PREFIXES):
        return 20
    return 10


def _derived(previous: Decimal | None, ratio: int | None, *, tick: Decimal = _CENT) -> Prices:
    if ratio is None or previous is None or not previous.is_finite() or previous <= 0:
        return None, None
    upper = max(previous + tick, _quantize(previous * (100 + ratio) / 100, tick))
    lower = max(tick, min(previous - tick, _quantize(previous * (100 - ratio) / 100, tick)))
    return upper, lower


def _reference(previous: Decimal, changes: list[Any], *, tick: Decimal = _CENT) -> Decimal | None:
    """
    每十股派息、配股价、送转及配股按上游顺序调整。
    """
    for row in changes:
        values = [number(getattr(row, key, None)) for key in ("c1_value", "c2_value", "c3_value", "c4_value")]
        if any(v is None or not v.is_finite() or v < 0 for v in values):
            return None
        cash, price, bonus, rights = (v for v in values if v is not None)
        previous = (previous * 10 - cash + price * rights) / (10 + bonus + rights)
    return _quantize(previous, tick)


def _valid_bar(bar: Bar, *, tick: Decimal = _CENT) -> bool:
    prices = (bar.open, bar.high, bar.low, bar.close)
    if any(p is None or not p.is_finite() or p <= 0 or p != _quantize(p, tick) for p in prices):
        return False
    assert bar.open is not None and bar.high is not None and bar.low is not None and bar.close is not None
    return (
        bar.complete
        and bar.volume_shares is not None
        and bar.volume_shares.is_finite()
        and bar.volume_shares > 0
        and bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
    )


def _interval(raw: Any, period: str) -> tuple[datetime, datetime]:
    at = raw.time.astimezone(BEIJING)
    if period == "day":
        return datetime.combine(at.date(), time(9, 30), BEIJING), datetime.combine(at.date(), time(15), BEIJING)
    duration = int(period[:-1])
    end = at + timedelta(minutes=duration)
    for start_time, end_time in ((time(9, 30), time(11, 30)), (time(13), time(15))):
        start = datetime.combine(at.date(), start_time, BEIJING)
        if (
            start <= at
            and end <= datetime.combine(at.date(), end_time, BEIJING)
            and not (at - start).total_seconds() % (duration * 60)
        ):
            return at, end
    raise ValueError("分钟 K 线超出周期交易区间。")


def _bar(raw: Any, start: datetime, end: datetime, complete: bool) -> Bar:
    opening, high, low, close = (number(getattr(raw, k, None), price=True) for k in ("open", "high", "low", "close"))
    lots = number(getattr(raw, "volume_lots", None))
    return Bar(
        start,
        end,
        complete,
        opening,
        high,
        low,
        close,
        lots * 100 if lots is not None else None,
        number(getattr(raw, "amount", None)),
    )


def _date_value(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if type(value) is int:
        text = str(value)
        if len(text) == 8:
            try:
                return date.fromisoformat(text)
            except ValueError:
                return None
        return None
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _historical_limit_eligible(security: Security, info: _DirectoryInfo, trading_date: date) -> bool:
    if not is_ordinary_stock(security) or info.ordinary_a_share is False:
        return False
    label = (info.name or "").strip().upper()
    if label:
        risk = label.startswith(_RISK_WARNING_NAME_PREFIXES)
        if "退" in label or (not risk and label.startswith("S")):
            return False
    if security.code.startswith(_STAR_MARKET_CODE_PREFIX):
        return True
    if security.code.startswith(_CHINEXT_CODE_PREFIXES):
        return trading_date >= _CHINEXT_LIMIT_REFORM_DATE
    return trading_date >= _RISK_WARNING_LIMIT_REFORM_DATE


def _parse_historical_limit_row(row: Any, security: Security, trading_date: date) -> Prices:
    if _date_value(getattr(row, "trade_date", None)) != trading_date:
        return None, None
    status = getattr(row, "limit_status", None)
    if status is not None and status != "normal":
        return None, None
    row_name = getattr(row, "name", None)
    if isinstance(row_name, str) and "退" in row_name:
        return None, None
    tick = price_tick(security)
    upper = _parse_positive_decimal(getattr(row, "limit_up_price", None), tick)
    lower = _parse_positive_decimal(getattr(row, "limit_down_price", None), tick)
    if upper is None or lower is None or lower > upper:
        return None, None
    return upper, lower


def _auction_price(security: Security, tick: Any) -> Decimal | None:
    tick_unit = price_tick(security)
    raw_acc = getattr(tick, "price_acc_raw", None)
    if type(raw_acc) is int:
        if raw_acc < 0:
            return None
        if raw_acc > 0:
            return Decimal(raw_acc) * tick_unit
    price = number(getattr(tick, "price", None), price=True)
    if price is None or not price.is_finite() or price <= 0 or price != price.quantize(tick_unit, ROUND_HALF_UP):
        return None
    return price


def _is_suspended(bits: int | None) -> bool | None:
    """
    按 `0x053e` 交易状态字低六位判定停牌；深市非连续竞价间歇期低六位为 `0x34`–`0x36`（含 `0x20` 位），不能误判为停牌。
    """
    if bits is None:
        return None
    return (bits & 0x3F) == 0x20


def _parse_t_plus_zero(fields: dict[str, Any] | None) -> bool | None:
    if not fields:
        return None
    flags = fields.get("stock_tag_flags")
    if type(flags) is not int or flags < 0:
        return None
    return bool(flags & _T0_TAG_BIT)


def native_mac_reader() -> MacQuoteReader:
    """
    惰性加载 MAC 自定义字段报价（0x122B），按每批最多 80 只证券读取标签位与实时 IOPV。

    :return: 按证券列表、字段集合与预算查询 MAC 报价字段的函数。
    """
    hosts = cycle(())
    hosts_initialized = False

    def read_mac(
        securities: tuple[Security, ...],
        fields: tuple[str, ...],
        budget: Budget,
    ) -> dict[Security, dict[str, Any]]:
        nonlocal hosts, hosts_initialized
        from eltdx import mac
        from eltdx.mac.commands import SymbolQuotesCmd
        from eltdx.mac.hosts import MAC_HOSTS, MAC_PORT

        if not hosts_initialized:
            hosts = cycle(MAC_HOSTS)
            hosts_initialized = True
        bits = []
        if "t_plus_zero" in fields:
            bits.append(mac.FieldBit.STOCK_TAG_FLAGS)
        if "iopv" in fields:
            bits.append(mac.FieldBit.IOPV)
        if not securities or not bits:
            return {}
        selection = mac.FieldSelection(*bits)
        expected = set(securities)

        def collect() -> dict[Security, dict[str, Any]]:
            parsed: dict[Security, dict[str, Any]] = {}
            with mac.MacConnection(next(hosts), MAC_PORT, min(4.0, budget.remaining())) as connection:
                for offset in range(0, len(securities), _MAC_BATCH_SIZE):
                    budget.remaining()
                    batch = securities[offset : offset + _MAC_BATCH_SIZE]
                    stocks = [(_MAC_MARKETS[sec.market], sec.code) for sec in batch]
                    rows = connection.execute(SymbolQuotesCmd(stocks, selection))
                    for row in rows:
                        market = _EXCHANGE_BY_ID.get(row.market)
                        if market is None or not isinstance(row.code, str) or len(row.code) != 6:
                            continue
                        ident = Security(market, row.code)
                        if ident in expected:
                            parsed[ident] = dict(row.fields)
            return parsed

        return budget.read(collect)

    return read_mac


def native_belong_board_reader() -> BelongBoardReader:
    """
    惰性加载 MAC 个股所属板块查询（0x1218），批量读取证券所属的行业、概念、风格、地区等板块名称集合。

    :return: 按证券列表与预算查询所属板块名称集合的函数。
    """
    hosts = cycle(())
    hosts_initialized = False

    def read_blocks(securities: tuple[Security, ...], budget: Budget) -> dict[Security, frozenset[str]]:
        nonlocal hosts, hosts_initialized
        from eltdx import mac
        from eltdx.mac.commands import SymbolBelongBoardCmd
        from eltdx.mac.hosts import MAC_HOSTS, MAC_PORT

        if not hosts_initialized:
            hosts = cycle(MAC_HOSTS)
            hosts_initialized = True
        if not securities:
            return {}

        def collect() -> dict[Security, frozenset[str]]:
            parsed: dict[Security, frozenset[str]] = {}
            with mac.MacConnection(next(hosts), MAC_PORT, min(4.0, budget.remaining())) as connection:
                for sec in securities:
                    budget.remaining()
                    rows = connection.execute(SymbolBelongBoardCmd(_MAC_MARKETS[sec.market], sec.code))
                    names = frozenset(
                        name
                        for row in rows
                        if isinstance(getattr(row, "board_name", None), str) and (name := row.board_name.strip())
                    )
                    if names:
                        parsed[sec] = names
            return parsed

        return budget.read(collect)

    return read_blocks


class EltdxMarketCapability(MarketCapability):
    def __init__(
        self,
        clock: Clock,
        *,
        client: Any,
        slot: RequestSlot,
        source: str = "eltdx",
        errors: EltdxErrorTypes | None = None,
        mac_reader: MacQuoteReader | None = None,
        belong_board_reader: BelongBoardReader | None = None,
    ) -> None:
        self.clock = clock
        self._client = client
        self._source = source
        self._errors = errors or EltdxErrorTypes()
        self._soft_errors: tuple[type[BaseException], ...] = (
            Rejected,
            *self._errors.eltdx_errors,
            TypeError,
            ValueError,
            AttributeError,
            ArithmeticError,
        )
        self._historical_soft_errors: tuple[type[BaseException], ...] = (
            *self._errors.eltdx_errors,
            TypeError,
            ValueError,
            AttributeError,
            ArithmeticError,
            LookupError,
            RuntimeError,
        )
        self._slot = slot
        self._mac_reader = mac_reader
        self._belong_board_reader = belong_board_reader
        self._directory: OrderedDict[tuple[str, date], dict[str, list[Any]]] = OrderedDict()
        self._special_limits_cache: OrderedDict[date, dict[Security, Prices]] = OrderedDict()

    def _stamp(self, source_time: datetime | None = None) -> Stamp:
        return make_stamp(self.clock, source_time, source=self._source)

    def dragon_board(
        self, day: date, as_of: datetime, deadline: datetime, *, stop: StopSignal | None = None
    ) -> DragonBoard:
        """
        按指定日期读取沪深龙虎榜；收录命中标的范围的普通 A 股与场内 ETF，跳过范围外品种，两市均有有效记录时接受整张名单。
        """
        cutoff = min(as_of, self.clock.now()).astimezone(BEIJING)
        if datetime.combine(day, time(15), BEIJING) > cutoff:
            return DragonBoard(self._stamp(), day, None)

        def collect(budget: Budget) -> DragonBoard:
            response = budget.read(
                lambda: self._client.f10.call("CWServ.tdxsj_lhbd_lhbzl", params=["0", day.isoformat(), "1"])
            )
            if (
                not response.ok
                or len(response.tables) < 2
                or len(response.tables[1].rows) != 1
                or response.tables[1].rows[0].get("mxt") != day.isoformat()
            ):
                raise Rejected(Problem("read_failed", "龙虎榜回包无效或交易日期不符。"))
            members: set[Security] = set()
            for row in response.tables[0].rows:
                market, code = row.get("sc"), row.get("code")
                if (
                    type(market) is not int
                    or market not in (0, 1, 2)
                    or not isinstance(code, str)
                    or len(code) != 6
                    or not code.isascii()
                    or not code.isdigit()
                ):
                    raise Rejected(Problem("read_failed", "龙虎榜证券标识无效。"))
                expected_market = market_for(code)
                if expected_market is None:
                    continue
                if _EXCHANGE_BY_ID.get(market) != expected_market:
                    raise Rejected(Problem("read_failed", "龙虎榜证券与市场不匹配。"))
                members.add(Security(expected_market, code))
            covered = {member.market for member in members} == {"SH", "SZ"}
            return DragonBoard(self._stamp(), day, frozenset(members) if covered else None)

        return self._slot.run(deadline, collect, stop=stop)

    def limit_events(
        self, days: tuple[date, ...], as_of: datetime, deadline: datetime, *, stop: StopSignal | None = None
    ) -> LimitEvents:
        """
        读取明确日期的涨停事件；当前上游不提供完整日期清单，因此不声明名单完整。
        """
        cutoff = min(as_of, self.clock.now()).astimezone(BEIJING)
        selected = tuple(sorted(day for day in set(days) if datetime.combine(day, time(15), BEIJING) <= cutoff))
        if not selected:
            return LimitEvents(self._stamp(), frozenset(), ())

        def collect(budget: Budget) -> LimitEvents:
            response = budget.read(
                lambda: self._client.f10.limit_up_down_list(
                    selected[0].strftime("%Y%m%d"), selected[-1].strftime("%Y%m%d")
                )
            )
            if not response.ok:
                raise Rejected(Problem("read_failed", "逐日涨停事件读取失败。"))
            requested = set(selected)
            events = []
            for row in response.rows:
                event_day = _date_value(str(row.trading_date)) or _date_value(str(row.trading_date_value))
                exchange = (row.market or "").upper()
                if (
                    event_day is None
                    or event_day not in requested
                    or exchange not in {"SH", "SZ"}
                    or len(row.code or "") != 6
                ):
                    continue
                security = Security("SH" if exchange == "SH" else "SZ", row.code)
                if row.status not in {"limit_up", "broken"}:
                    continue
                events.append(
                    LimitEvent(
                        security,
                        event_day,
                        "sealed" if row.status == "limit_up" else "broken",
                        number(row.seal_amount),
                        row.broken_count,
                    )
                )
            return LimitEvents(self._stamp(), frozenset(), tuple(events))

        return self._slot.run(deadline, collect, stop=stop)

    def closing_limits(
        self,
        security: Security,
        days: tuple[date, ...],
        sessions: tuple[date, ...],
        as_of: datetime,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> LimitEvents | None:
        """
        按已收盘交易日逐股补齐普通 A 股封板状态；场内 ETF 不作猜测补算，直接返回 None。
        """
        from app.plugin_api.market import LimitBasis

        code = symbol(security)
        if is_etf_security(security):
            return None
        tick = price_tick(security)
        cutoff = min(as_of, self.clock.now()).astimezone(BEIJING)
        wanted = set(days)
        indexes = [
            i
            for i, day in enumerate(sessions)
            if i >= 5 and day in wanted and datetime.combine(day, time(15), BEIJING) <= cutoff
        ]
        if not indexes:
            return None

        def collect(budget: Budget) -> LimitEvents | None:
            info = self._security_info(security, self.clock.now().astimezone(BEIJING).date(), budget)
            name, ordinary = info.name, info.ordinary_a_share
            observed = replace(security, name=name)
            finance = budget.read(lambda: self._client.corporate.finance_batch([code], on_missing="skip"))
            if len(finance.records) != 1:
                return None
            listing = _date_value(getattr(_one(finance.records, security), "ipo_date", None))
            if listing is None:
                return None
            eligible = [i for i in indexes if listing <= sessions[i - 5]]
            if not eligible:
                return None
            changes = budget.read(lambda: self._client.corporate.capital_changes(code))
            if changes is None:
                return None
            check_identity(changes, security)
            actions: dict[date, list[Any]] = {}
            for change in changes.records:
                if change.category_raw == 1:
                    check_identity(change, security)
                    if change.date is None:
                        return None
                    actions.setdefault(change.date, []).append(change)
            bars = self._daily_bars(security, sessions[eligible[0] - 1], cutoff, budget)
            basis = []
            events = []
            for i in eligible:
                day = sessions[i]
                ratio = _ratio(security, name, ordinary, day, historical=True)
                before = bars.get(sessions[i - 1])
                current = bars.get(day)
                if ratio is None or before is None or current is None or before.close is None:
                    continue
                if not _valid_bar(before, tick=tick) or not _valid_bar(current, tick=tick):
                    continue
                daily_actions = actions.get(day, [])
                reference = _reference(before.close, daily_actions, tick=tick)
                upper, lower = _derived(reference, ratio, tick=tick)
                if reference is None or upper is None or lower is None:
                    continue
                assert current.high is not None and current.low is not None and current.close is not None
                if current.high > upper or current.low < lower:
                    continue
                status = "sealed" if current.close == upper else "unsealed"
                events.append(LimitEvent(observed, day, status))
                basis.append(
                    LimitBasis(
                        observed, day, sessions[i - 1], reference, ratio, upper, current.close, bool(daily_actions)
                    )
                )
            return LimitEvents(replace(self._stamp(), limit_basis=tuple(basis)), frozenset(), tuple(events))

        return self._slot.run(deadline, collect, stop=stop)

    def _daily_bars(self, security: Security, first: date, cutoff: datetime, budget: Budget) -> dict[date, Bar]:
        code = symbol(security)
        offset = 0
        bars: dict[date, Bar] = {}
        span = (self.clock.now().astimezone(BEIJING).date() - first).days + 1
        while offset < span:
            count = min(800, span - offset)
            page = budget.read(
                lambda start=offset, n=count: self._client.bars.get(
                    code, period="day", adjust="none", start=start, count=n, all_pages=False, bar_time="start"
                )
            )
            check_identity(page, security)
            if not page.bars:
                break
            for raw in reversed(page.bars):
                start, end = _interval(raw, "day")
                day = start.date()
                if day < first:
                    return bars
                if end <= cutoff:
                    if day in bars:
                        raise Rejected(Problem("missing_input", "日线日期重复。", subject=security))
                    bars[day] = _bar(raw, start, end, True)
            offset += len(page.bars)
            if first in bars or len(page.bars) < count:
                break
        return bars

    def _codes(self, market: str, day: date, budget: Budget) -> dict[str, list[Any]]:
        key = (market, day)
        cached = self._directory.get(key)
        if cached is not None:
            self._directory.move_to_end(key)
            return cached
        rows: dict[str, list[Any]] = {}
        offset = 0
        while page := budget.read(
            lambda start=offset: self._client.codes.list(market.lower(), start=start, limit=1600)
        ):
            for row in page:
                rows.setdefault(row.code, []).append(row)
            offset += len(page)
        self._directory[key] = rows
        self._directory.move_to_end(key)
        while len(self._directory) > 4:
            self._directory.popitem(last=False)
        return rows

    def _security_info(self, security: Security, day: date, budget: Budget) -> _DirectoryInfo:
        matches = self._codes(security.market, day, budget).get(security.code)
        if not matches:
            return _DirectoryInfo(None, None, None)
        row = _one(matches, security)
        name = row.name.strip() if row.name else None
        category = getattr(row, "category", None)
        if not category or category == "unknown":
            return _DirectoryInfo(name or None, None, None)
        if category == "a_share":
            ordinary = is_ordinary_stock(security)
            if ordinary:
                _validate_directory_row(security, row)
            return _DirectoryInfo(name or None, ordinary, False)
        if category == "etf":
            etf = is_etf_security(security)
            if etf:
                _validate_directory_row(security, row)
            return _DirectoryInfo(name or None, False, etf)
        return _DirectoryInfo(name or None, False, False)

    def _special_limits(self, day: date, budget: Budget) -> dict[Security, Prices]:
        cached = self._special_limits_cache.get(day)
        if cached is not None:
            self._special_limits_cache.move_to_end(day)
            return cached
        records = budget.read(lambda: self._client.limits.scan_special())
        parsed: dict[Security, Prices] = {}
        for row in records:
            exchange = getattr(row, "exchange", None)
            code = getattr(row, "code", None)
            if not isinstance(exchange, str) or not isinstance(code, str):
                continue
            market = exchange.upper()
            if market not in {"SH", "SZ"} or market_for(code) != market:
                continue
            security = Security("SH" if market == "SH" else "SZ", code)
            tick = price_tick(security)
            upper = _parse_positive_decimal(getattr(row, "limit_up_price", None), tick)
            lower = _parse_positive_decimal(getattr(row, "limit_down_price", None), tick)
            if upper is not None and lower is not None and lower <= upper:
                parsed[security] = (upper, lower)
            else:
                parsed[security] = (None, None)
        self._special_limits_cache[day] = parsed
        self._special_limits_cache.move_to_end(day)
        while len(self._special_limits_cache) > 4:
            self._special_limits_cache.popitem(last=False)
        return parsed

    def _read_special_limits(self, day: date, budget: Budget) -> tuple[dict[Security, Prices] | None, bool]:
        try:
            return self._special_limits(day, budget), False
        except self._soft_errors:
            budget.remaining()
            return None, True

    def _ordinary_quote_directory(
        self, security: Security, day: date, budget: Budget
    ) -> tuple[_DirectoryInfo | None, list[Problem]]:
        try:
            return self._security_info(security, day, budget), []
        except self._soft_errors:
            budget.remaining()
            return None, _limit_read_problems(security)

    def _snapshot(
        self,
        security: Security,
        raw: Any,
        info: _DirectoryInfo | None,
        issues: list[Problem],
        received_at: datetime | None = None,
        *,
        special_limits: dict[Security, Prices] | None = None,
    ) -> Quote:
        evidence = self._stamp(getattr(raw, "source_time", None))
        if received_at is not None:
            evidence = replace(evidence, received_at=received_at, trading_date=received_at.astimezone(BEIJING).date())
        actual_open = number(getattr(raw, "open_price", None), price=True)
        opening = actual_open if evidence.received_at.astimezone(BEIJING).time() >= time(9, 25) else None
        previous = number(getattr(raw, "pre_close_price", None), price=True)
        last = number(getattr(raw, "last_price", None), price=True)
        pct = (last / previous - 1) * 100 if previous and last else None
        name = info.name if info is not None else None
        if is_index_security(security) or info is None:
            upper, lower = None, None
        elif is_etf_security(security):
            if info.exchange_traded_etf is False or special_limits is None:
                upper, lower = None, None
            elif security in special_limits:
                upper, lower = special_limits[security]
            else:
                upper, lower = _derived(
                    previous,
                    _etf_ratio(security, info.name, info.exchange_traded_etf),
                    tick=price_tick(security),
                )
        else:
            upper, lower = _derived(
                previous, _ratio(security, info.name, info.ordinary_a_share, evidence.trading_date, historical=False)
            )
        lots = number(getattr(raw, "total_hand", None))
        return Quote(
            replace(security, name=name),
            evidence,
            last,
            opening,
            previous,
            pct,
            upper,
            lower,
            (),
            (),
            None,
            high=number(getattr(raw, "high_price", None), price=True),
            low=number(getattr(raw, "low_price", None), price=True),
            volume_shares=lots * 100 if lots is not None else None,
            amount=number(getattr(raw, "amount", None)),
            problems=tuple(issues),
        )

    def auction(
        self,
        security: Security,
        day: date,
        session: AuctionSession,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> AuctionResult:
        """
        仅从当日成交明细核实指定场次的正式成交，成交手数转为股数。
        """
        return self._slot.run(deadline, lambda budget: self._auction(security, day, session, budget), stop=stop)

    def _session_date(self, day: date, budget: Budget) -> date | None:
        transport = getattr(self._client, "transport", None)
        current = getattr(transport, "server_date", None)
        if type(current) is date and current == day:
            return current
        ack = budget.read(lambda: self._client.session.heartbeat())
        value = getattr(ack, "server_date", None)
        return value if type(value) is date else None

    def _auction(self, security: Security, day: date, session: AuctionSession, budget: Budget) -> AuctionResult:
        security = Security(security.market, security.code)
        code = symbol(security)
        now = self.clock.now().astimezone(BEIJING)
        at = datetime.combine(day, time(9, 25) if session == "open" else time(15), BEIJING)
        if day != now.date() or now < at:
            raise Rejected(Problem("missing_input", "仅可核实当日已结束的竞价。", subject=security))
        if is_etf_security(security) or (security.market, day) in self._directory:
            try:
                self._security_info(security, day, budget)
            except _DirectoryInvalid as exc:
                raise Rejected(exc.problem) from None
            except self._soft_errors:
                budget.remaining()
        page = budget.read(lambda: self._client.trades.today(code))
        check_identity(page, security)
        now_minutes = now.hour * 60 + now.minute
        has_future_tick = any(row.time_minutes > now_minutes + 1 for row in page.ticks)
        start = 0
        for _ in range(99):
            if has_future_tick or session != "open" or page.opening_matches or not 0 < page.count == page.request_count:
                break
            if page.trading_date not in (None, day) or page.start != start:
                break
            start += page.count
            page = budget.read(lambda start=start: self._client.trades.today(code, start=start))
            check_identity(page, security)
        records = page.opening_matches if session == "open" else page.actual_trades
        matches = [row for row in records if row.time_minutes == at.hour * 60 + at.minute]
        if (
            len(matches) != 1
            or has_future_tick
            or page.trading_date not in (None, day)
            or matches[0].trade_datetime not in (None, at)
            or (
                page.trading_date is None
                and matches[0].trade_datetime is None
                and self._session_date(day, budget) != day
            )
        ):
            problem = Problem("missing_input", "当日明细无法核实唯一的最终竞价成交。", subject=security)
            return AuctionResult(security, self._stamp(), session, None, None, problem)
        tick = matches[0]
        price = _auction_price(security, tick)
        shares = tick.volume * 100 if type(tick.volume) is int and tick.volume >= 0 else None
        problem = None
        if price is None or shares is None:
            problem = Problem("missing_input", "正式竞价成交的价量不完整。", subject=security)
        return AuctionResult(security, self._stamp(at), session, price, shares, problem)

    def quote(self, security: Security, deadline: datetime, *, stop: StopSignal | None = None) -> Quote:
        """
        原生读取单只证券快照、涨跌停推算与五档盘口，分别保留采集依据。

        :param security: 目标沪深标的范围证券或参考指数身份。
        :param deadline: 本次读取的绝对截止时点。
        :param stop: 可选协作停止信号。
        :return: 实时报价与五档盘口对象。
        :raises Rejected: 超时、证券缺失或上游失败时抛出。
        """
        code = market_symbol(security)
        index_mode = is_index_security(security)

        def collect(budget: Budget) -> Quote:
            day = self.clock.now().astimezone(BEIJING).date()
            special_limits: dict[Security, Prices] | None = None
            try:
                if index_mode:
                    try:
                        info: _DirectoryInfo | None = self._security_info(security, day, budget)
                    except self._soft_errors:
                        budget.remaining()
                        info = None
                    issues: list[Problem] = []
                elif is_etf_security(security):
                    info = self._security_info(security, day, budget)
                    special_limits, special_failed = self._read_special_limits(day, budget)
                    issues = _limit_read_problems(security) if special_failed else []
                else:
                    info, issues = self._ordinary_quote_directory(security, day, budget)
            except _DirectoryInvalid as exc:
                raise Rejected(exc.problem) from None
            raw = _one(budget.read(lambda: self._client.quotes.get_snapshots([code])), security)
            result = self._snapshot(security, raw, info, issues, special_limits=special_limits)
            if index_mode:
                return result
            issues = list(result.problems)
            try:
                page = budget.read(lambda: self._client.quotes.get_depth([code]))
                depth = _one(page.records, security)
                book = replace(
                    self._stamp(),
                    identity_problem="五档行情时刻无交易日期且仅在盘口变动时更新，无可靠市场时间或序号。",
                )
                bids, asks = _levels(depth.buy_levels), _levels(depth.sell_levels)
            except self._soft_errors:
                budget.remaining()
                bids, asks, book = (), (), None
                issues.extend(
                    Problem("read_failed", "五档盘口不可用。", subject=security, field=field)
                    for field in ("bids", "asks")
                )
            return replace(result, bids=bids, asks=asks, book_stamp=book, problems=tuple(issues))

        return self._slot.run(deadline, collect, stop=stop)

    def quote_many(
        self,
        securities: tuple[Security, ...],
        deadline: datetime,
        *,
        fields: tuple[str, ...],
        stop: StopSignal | None = None,
    ) -> dict[Security, Quote | Problem]:
        """
        按每批最多 80 只证券批量读取快照，不读五档；请求字段包含 `"iopv"` 时按需批量读取在围场内 ETF 的实时参考净值，
        包含 `"auction_unmatched_shares"` 或 `"auction_unmatched_ratio"` 时于 09:25 后按需读取开盘集合竞价末点未匹配净量与未匹配比。
        单个证券缺失逐项返回 `Problem("missing_input")`，`upper_limit`/`lower_limit`/`iopv`/开盘竞价未匹配字段读取失败时
        保留其余报价字段并附加字段级 `Problem("read_failed", field=...)`；公共读取失败或超时抛 Rejected。

        :param securities: 目标证券元组。
        :param deadline: 本次读取的绝对截止时点。
        :param fields: 因子依赖的报价字段集合。
        :param stop: 可选协作停止信号。
        :return: 每只请求证券对应的 Quote 或 Problem。
        :raises Rejected: 公共读取失败或超时时抛出。
        """
        securities = tuple(dict.fromkeys(securities))
        for security in securities:
            market_symbol(security)
        if not securities:
            return {}
        limits = bool(set(fields) & _LIMIT_FIELDS)
        need_iopv = "iopv" in fields
        unmatched_fields = _AUCTION_UNMATCHED_FIELDS.intersection(fields)

        def collect(budget: Budget) -> dict[Security, Quote | Problem]:
            day = self.clock.now().astimezone(BEIJING).date()
            result: dict[Security, Quote | Problem] = {}
            for offset in range(0, len(securities), 80):
                batch = securities[offset : offset + 80]
                names: dict[Security, tuple[_DirectoryInfo | None, list[Problem]]] = {}
                valid_batch: list[Security] = []
                for security in batch:
                    try:
                        if is_etf_security(security):
                            names[security] = (self._security_info(security, day, budget), [])
                        elif limits and not is_index_security(security):
                            names[security] = self._ordinary_quote_directory(security, day, budget)
                    except _DirectoryInvalid as exc:
                        result[security] = exc.problem
                        continue
                    valid_batch.append(security)
                if not valid_batch:
                    continue
                special_limits: dict[Security, Prices] | None = None
                special_failed = False
                if limits and any(is_etf_security(sec) for sec in valid_batch):
                    special_limits, special_failed = self._read_special_limits(day, budget)
                codes = [market_symbol(security) for security in valid_batch]
                response = budget.read(lambda codes=codes: self._client.quotes.get_snapshots(codes, on_missing="skip"))
                received_at = self.clock.now()
                records = _indexed(response)
                if need_iopv:
                    etf_targets = tuple(
                        Security(sec.market, sec.code)
                        for sec in valid_batch
                        if sec in records
                        and is_etf_security(sec)
                        and ((info := names.get(sec, (None, []))[0]) is None or info.exchange_traded_etf is not False)
                    )
                    iopv_targets = set(etf_targets)
                    iopv_map, iopv_failed = self._read_iopv(etf_targets, budget)
                else:
                    iopv_targets = set()
                    iopv_map, iopv_failed = {}, False
                for security in valid_batch:
                    if security not in records:
                        result[security] = _missing(security)
                        continue
                    info_entry, issues = names.get(security, (None, []))
                    issues = list(issues)
                    if limits and special_failed and is_etf_security(security):
                        issues.extend(_limit_read_problems(security))
                    iopv_value: Decimal | None = None
                    if security in iopv_targets:
                        if iopv_failed:
                            issues.append(
                                Problem("read_failed", "实时 IOPV 读取失败。", subject=security, field="iopv")
                            )
                        else:
                            iopv_value = iopv_map.get(security)
                    quote = self._snapshot(
                        security,
                        records[security],
                        info_entry,
                        issues,
                        received_at,
                        special_limits=special_limits,
                    )
                    if iopv_value is not None:
                        quote = replace(quote, iopv=iopv_value)
                    if is_index_security(security):
                        result[security] = quote
                        continue
                    code = market_symbol(security)
                    if {"auction_price", "auction_amount"}.intersection(fields) and quote.open is not None:
                        final = self._auction(security, day, "open", budget)
                        if final.price == quote.open:
                            quote = replace(
                                quote,
                                auction_price=quote.open,
                                auction_amount=number(getattr(records[security], "open_amount_yuan", None)),
                            )
                    if unmatched_fields and received_at.astimezone(BEIJING).time() >= time(9, 25):
                        unmatched_shares, unmatched_ratio, unmatched_failed = self._read_open_auction_imbalance(
                            security, day, received_at, budget
                        )
                        if unmatched_failed:
                            quote = replace(
                                quote,
                                problems=quote.problems
                                + tuple(_auction_unmatched_read_problems(security, unmatched_fields)),
                            )
                        elif unmatched_shares is not None or unmatched_ratio is not None:
                            quote = replace(
                                quote,
                                auction_unmatched_shares=unmatched_shares,
                                auction_unmatched_ratio=unmatched_ratio,
                            )
                    if "main_net_inflow" in fields and received_at.astimezone(BEIJING).time() >= time(9, 30):
                        flow = budget.read(lambda code=code: self._client.money_flow.daily(code))
                        if getattr(flow, "full_code", None) == symbol(security):
                            today = next((row for row in flow.records if row.date == day), None)
                            if today is not None:
                                source_time = getattr(today, "source_time", None)
                                quote = replace(
                                    quote,
                                    main_net_inflow=number(today.main_net),
                                    flow_stamp=self._stamp(source_time),
                                )
                    result[security] = quote
            return result

        return self._slot.run(deadline, collect, stop=stop)

    def _read_open_auction_imbalance(
        self, security: Security, day: date, received_at: datetime, budget: Budget
    ) -> tuple[Decimal | None, Decimal | None, bool]:
        code = symbol(security)
        try:
            series = budget.read(lambda code=code: self._client.auctions.series(code))
            if series is None:
                raise ValueError("开盘集合竞价明细响应为空。")
            check_identity(series, security)
            points = getattr(series, "points", None)
            if points is None:
                raise ValueError("开盘集合竞价明细缺少点位序列。")
            series_day = getattr(series, "trading_date", None)
            if series_day not in (None, day):
                return None, None, False
            if series_day is None and self._session_date(day, budget) != day:
                return None, None, False
            now_bj = received_at.astimezone(BEIJING)
            now_seconds = now_bj.hour * 3600 + now_bj.minute * 60 + now_bj.second
            if any(type(sec := getattr(pt, "time_seconds", None)) is int and sec > now_seconds + 60 for pt in points):
                return None, None, False
            morning_points = [
                pt
                for pt in points
                if type(sec := getattr(pt, "time_seconds", None)) is int
                and _OPEN_AUCTION_START_SECONDS <= sec <= _OPEN_AUCTION_END_SECONDS
            ]
            if not morning_points:
                return None, None, False
            final_point = max(enumerate(morning_points), key=lambda pair: (pair[1].time_seconds, pair[0]))[1]
            unmatched_lots = getattr(final_point, "unmatched_signed_raw", None)
            matched_lots = getattr(final_point, "matched_volume", None)
            if type(unmatched_lots) is not int or type(matched_lots) is not int or matched_lots < 0:
                raise ValueError("开盘集合竞价未匹配字段格式无效。")
            unmatched_shares = Decimal(unmatched_lots) * 100
            unmatched_ratio = Decimal(unmatched_lots) / Decimal(matched_lots) if matched_lots > 0 else None
            return unmatched_shares, unmatched_ratio, False
        except self._soft_errors:
            budget.remaining()
            return None, None, True

    def _read_mac_field(
        self, securities: tuple[Security, ...], field: str, budget: Budget
    ) -> dict[Security, dict[str, Any]] | None:
        if not securities or self._mac_reader is None:
            return {}
        try:
            return self._mac_reader(securities, (field,), budget)
        except (*self._soft_errors, *self._errors.transport_errors):
            budget.remaining()
            return None

    def _read_t_plus_zero(self, securities: tuple[Security, ...], budget: Budget) -> dict[Security, bool | None]:
        raw = self._read_mac_field(securities, "t_plus_zero", budget) or {}
        return {security: _parse_t_plus_zero(raw.get(security)) for security in securities}

    def _read_iopv(
        self, securities: tuple[Security, ...], budget: Budget
    ) -> tuple[dict[Security, Decimal | None], bool]:
        raw = self._read_mac_field(securities, "iopv", budget)
        if raw is None:
            return {}, True
        return {
            security: _parse_positive_decimal((raw.get(security) or {}).get("iopv"), _IOPV_QUANT)
            for security in securities
        }, False

    def facts(
        self,
        security: Security,
        deadline: datetime,
        *,
        financial: bool = False,
        stop: StopSignal | None = None,
    ) -> SecurityFacts:
        """
        原生读取单只证券目录名称、品种分类、当日回转属性与停牌位，按需附带普通 A 股财务股本及独立采集依据。

        :param security: 目标沪深标的范围证券或参考指数身份。
        :param deadline: 本次读取的绝对截止时点。
        :param financial: 为真时对普通 A 股读取流通股本与总股本（股）；场内 ETF 跳过财报查询。
        :param stop: 可选协作停止信号。
        :return: 辅助事实对象，未知字段保持 None。
        :raises Rejected: 超时、证券缺失或上游失败时抛出。
        """
        code = market_symbol(security)
        index_mode = is_index_security(security)

        def collect(budget: Budget) -> SecurityFacts:
            day = self.clock.now().astimezone(BEIJING).date()
            try:
                info = self._security_info(security, day, budget)
            except _DirectoryInvalid as exc:
                raise Rejected(exc.problem) from None
            if index_mode:
                return _index_facts(replace(security, name=info.name), self._stamp())
            rows = budget.read(lambda: self._client.quotes.legacy([code]))
            raw = _one(rows, security) if rows else None
            bits = getattr(raw, "trading_status_raw", None)
            evidence = self._stamp(getattr(raw, "source_time", None))
            ident = Security(security.market, security.code)
            if info.exchange_traded_etf is True:
                st: bool | None = False
                t_plus_zero = self._read_t_plus_zero((ident,), budget).get(ident)
            elif info.ordinary_a_share is True:
                st = info.name.upper().startswith(("ST", "*ST", "SST", "S*ST")) if info.name else None
                t_plus_zero = False
            else:
                st = None
                t_plus_zero = None
            result = SecurityFacts(
                replace(security, name=info.name),
                evidence,
                info.ordinary_a_share,
                st,
                _is_suspended(bits),
                exchange_traded_etf=info.exchange_traded_etf,
                t_plus_zero=t_plus_zero,
            )
            if financial and not is_etf_security(security):
                page = budget.read(lambda: self._client.corporate.finance_batch([code]))
                finance = _one(page.records, security)
                result = replace(
                    result,
                    circulating_shares=number(finance.circulating_shares, price=True),
                    total_shares=number(finance.total_shares, price=True),
                    finance_stamp=self._stamp(),
                )
            return result

        return self._slot.run(deadline, collect, stop=stop)

    def facts_many(
        self,
        securities: tuple[Security, ...],
        deadline: datetime,
        *,
        fields: tuple[str, ...],
        stop: StopSignal | None = None,
    ) -> dict[Security, SecurityFacts | Problem]:
        """
        按每批最多 80 只证券批量读取名称、品种身份、当日回转属性、行业或普通 A 股股本事实；不触发停牌位请求。

        :param securities: 目标证券元组。
        :param deadline: 本次读取的绝对截止时点。
        :param fields: 依赖的辅助事实字段名集合。
        :param stop: 可选协作停止信号。
        :return: 每只请求证券对应的 SecurityFacts 或 Problem。
        :raises Rejected: 公共读取失败或超时时抛出。
        """
        securities = tuple(dict.fromkeys(Security(sec.market, sec.code) for sec in securities))
        for security in securities:
            market_symbol(security)
        if not securities:
            return {}
        field_set = set(fields)
        financial = bool(field_set & _FINANCE_FIELDS)
        need_directory = bool(field_set & _DIRECTORY_INFO_FIELDS)
        need_t0 = "t_plus_zero" in field_set
        need_industry = "industry" in field_set
        need_blocks = "blocks" in field_set

        def collect(budget: Budget) -> dict[Security, SecurityFacts | Problem]:
            day = self.clock.now().astimezone(BEIJING).date()
            result: dict[Security, SecurityFacts | Problem] = {}
            if financial:
                stock_securities = tuple(sec for sec in securities if is_ordinary_stock(sec))
                for security in securities:
                    if is_index_security(security):
                        result[security] = _index_facts(security, self._stamp())
                    elif not is_ordinary_stock(security):
                        result[security] = SecurityFacts(security, self._stamp(), None, None, None)
                for offset in range(0, len(stock_securities), 80):
                    batch = stock_securities[offset : offset + 80]
                    codes = [symbol(security) for security in batch]
                    page = budget.read(
                        lambda codes=codes: self._client.corporate.finance_batch(codes, on_missing="skip")
                    )
                    records = _indexed(page.records)
                    for security in batch:
                        if security not in records:
                            result[security] = _missing(security)
                            continue
                        raw = records[security]
                        evidence = self._stamp()
                        result[security] = SecurityFacts(
                            security,
                            evidence,
                            None,
                            None,
                            None,
                            circulating_shares=number(raw.circulating_shares, price=True),
                            total_shares=number(raw.total_shares, price=True),
                            finance_stamp=evidence,
                            listing_date=_date_value(getattr(raw, "ipo_date", None)),
                        )
            else:
                for security in securities:
                    if is_index_security(security):
                        result[security] = _index_facts(security, self._stamp())
                    else:
                        result[security] = SecurityFacts(security, self._stamp(), None, None, None)
            if need_directory:
                for security, entry in list(result.items()):
                    if not isinstance(entry, SecurityFacts):
                        continue
                    try:
                        info = self._security_info(security, day, budget)
                    except _DirectoryInvalid as exc:
                        result[security] = exc.problem
                        continue
                    if is_index_security(security):
                        result[security] = replace(
                            entry,
                            stamp=self._stamp(),
                            security=replace(security, name=info.name),
                            ordinary_a_share=False,
                            exchange_traded_etf=False,
                            st=False,
                            t_plus_zero=None,
                        )
                    else:
                        result[security] = replace(
                            entry,
                            stamp=self._stamp(),
                            security=replace(security, name=info.name),
                            ordinary_a_share=info.ordinary_a_share,
                            exchange_traded_etf=info.exchange_traded_etf,
                            st=False if info.exchange_traded_etf is True else entry.st,
                            t_plus_zero=False if info.ordinary_a_share is True else None,
                        )
                if need_t0:
                    etf_targets = tuple(
                        sec
                        for sec, entry in result.items()
                        if isinstance(entry, SecurityFacts) and entry.exchange_traded_etf is True
                    )
                    if etf_targets:
                        t0_map = self._read_t_plus_zero(etf_targets, budget)
                        for sec in etf_targets:
                            entry = result[sec]
                            if isinstance(entry, SecurityFacts):
                                result[sec] = replace(entry, stamp=self._stamp(), t_plus_zero=t0_map.get(sec))
            if need_industry:
                for security, entry in list(result.items()):
                    if not isinstance(entry, SecurityFacts) or not is_ordinary_stock(security):
                        continue
                    response = budget.read(lambda code=security.code: self._client.f10.stock_industry_rank(code))
                    if not response.ok:
                        raise Rejected(Problem("read_failed", "行业资料读取失败。"))
                    row = next((row for table in response.tables for row in table.rows if row.get("hy_name")), None)
                    if row is None:
                        continue
                    evidence = self._stamp()
                    result[security] = replace(
                        entry,
                        stamp=evidence,
                        industry=str(row["hy_name"]).strip() or None,
                    )
            if need_blocks:
                block_targets = tuple(
                    sec
                    for sec, entry in result.items()
                    if isinstance(entry, SecurityFacts) and not is_index_security(sec)
                )
                if block_targets:
                    if self._belong_board_reader is None:
                        raise Rejected(Problem("read_failed", "所属板块资料读取不可用。"))
                    raw_blocks = self._belong_board_reader(block_targets, budget)
                    for sec in block_targets:
                        entry = result[sec]
                        if not isinstance(entry, SecurityFacts):
                            continue
                        names = {
                            name
                            for item in raw_blocks.get(sec, frozenset())
                            if isinstance(item, str) and (name := item.strip())
                        }
                        if entry.industry:
                            names.add(entry.industry)
                        if names:
                            result[sec] = replace(entry, stamp=self._stamp(), blocks=frozenset(names))
            return result

        return self._slot.run(deadline, collect, stop=stop)

    def history(
        self,
        security: Security,
        spec: InputSpec,
        as_of: datetime,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> History:
        """
        按每页最多 800 根分页读取实际 K 线，空页表示取尽并抛 `history_short`；保留进行中 K 线首页采集时点。

        :param security: 目标沪深标的范围证券或参考指数身份。
        :param spec: 周期、复权、是否含进行中 K 线及窗口根数。
        :param as_of: 历史窗口截止时刻。
        :param deadline: 本次读取的绝对截止时点。
        :param stop: 可选协作停止信号。
        :return: 按时间升序排列的 History。
        :raises Rejected: 根数不足、超时或上游失败时抛出。
        """
        code = market_symbol(security)
        as_of_bj = as_of.astimezone(BEIJING)

        def collect(budget: Budget) -> History:
            rows: list[Bar] = []
            offset = 0
            live_stamp: Stamp | None = None
            target = spec.window
            while len(rows) < target:
                count = min(800, target - len(rows)) if not offset or rows else 800
                page = budget.read(
                    lambda start=offset, n=count: self._client.bars.get(
                        code,
                        period=spec.period,
                        adjust=_ADJUST[spec.adjustment],
                        start=start,
                        count=n,
                        all_pages=False,
                        bar_time="start",
                    )
                )
                received = self._stamp()
                check_identity(page, security)
                if not page.bars:
                    raise Rejected(Problem("history_short", "实际 K 线根数不足。", subject=security))
                for raw in reversed(page.bars):
                    start, end = _interval(raw, spec.period)
                    complete = end <= as_of_bj
                    if complete or (spec.include_in_progress and start <= as_of_bj < end and self.clock.now() < end):
                        if not complete:
                            live_stamp = received
                        rows.append(_bar(raw, start, end, complete))
                        if len(rows) == target:
                            break
                offset += len(page.bars)
            evidence = live_stamp or self._stamp()
            rows.reverse()
            return History(Security(security.market, security.code), spec, evidence, tuple(rows))

        return self._slot.run(deadline, collect, stop=stop)

    def _intraday_from_1m_bars(
        self,
        ident: Security,
        code: str,
        trading_date: date,
        tick: Decimal,
        *,
        index_mode: bool,
        budget: Budget,
    ) -> HistoricalIntraday | None:
        day_bars: list[HistoricalMinuteBar] = []
        seen_starts: set[datetime] = set()
        seen_newer = False
        seen_older = False
        prev_close: Decimal | None = None
        first_raw: Any = None
        offset = 0
        for _ in range(_ONE_MINUTE_MAX_PAGES):
            page = budget.read(
                lambda start=offset: self._client.bars.get(
                    code,
                    period="1m",
                    adjust="none",
                    start=start,
                    count=800,
                    all_pages=False,
                    bar_time="start",
                )
            )
            check_identity(page, ident)
            if not page.bars:
                break
            for raw in reversed(page.bars):
                start, end = _interval(raw, "1m")
                bar_day = start.date()
                if bar_day > trading_date:
                    seen_newer = True
                    continue
                if bar_day == trading_date:
                    if start in seen_starts:
                        raise Rejected(Problem("read_failed", "1 分钟 K 线时间重复。", subject=ident))
                    seen_starts.add(start)
                    day_bars.append(_historical_minute_bar(raw, start, end, tick, index_mode=index_mode))
                    first_raw = raw
                    continue
                seen_older = True
                prev_close = _milli_price(getattr(raw, "close_price_milli", None), getattr(raw, "close", None), tick)
                break
            if seen_older:
                break
            earliest_day = _interval(page.bars[0], "1m")[0].date()
            if not day_bars and (earliest_day - trading_date).days > _ONE_MINUTE_WINDOW_CALENDAR_DAYS:
                break
            if len(page.bars) < 800:
                break
            offset += len(page.bars)

        if day_bars:
            day_bars.reverse()
            if prev_close is None and first_raw is not None:
                prev_close = _milli_price(getattr(first_raw, "last_close_price_milli", None), None, tick)
            return HistoricalIntraday(
                ident,
                trading_date,
                self._stamp(),
                "ohlc",
                prev_close,
                day_bars[0].open,
                tuple(day_bars),
            )
        if seen_newer and seen_older:
            return HistoricalIntraday(ident, trading_date, self._stamp(), "ohlc", prev_close, None, ())
        return None

    def _intraday_from_minutes_history(
        self,
        ident: Security,
        code: str,
        trading_date: date,
        tick: Decimal,
        *,
        index_mode: bool,
        budget: Budget,
    ) -> HistoricalIntraday:
        series = budget.read(lambda: self._client.minutes.history(code, trading_date))
        if series is None:
            raise Rejected(Problem("read_failed", "历史分时响应为空。", subject=ident))
        check_identity(series, ident)
        series_day = _date_value(getattr(series, "trading_date", None))
        if series_day != trading_date:
            raise Rejected(Problem("read_failed", "历史分时返回交易日与请求日期不符。", subject=ident))
        prev_close = _parse_positive_decimal(getattr(series, "prev_close", None), tick)
        raw_open = _parse_positive_decimal(getattr(series, "open_price", None), tick)
        points = getattr(series, "points", ())
        if not points:
            return HistoricalIntraday(ident, trading_date, self._stamp(), "tick_series", prev_close, None, ())
        if not index_mode:
            volumes = [getattr(point, "volume", None) for point in points]
            for volume in volumes:
                if volume is not None and (type(volume) is not int or volume < 0):
                    raise ValueError("历史分时成交量格式无效。")
            non_null_volumes = [volume for volume in volumes if volume is not None]
            if non_null_volumes and all(volume == 0 for volume in non_null_volumes):
                return HistoricalIntraday(ident, trading_date, self._stamp(), "tick_series", prev_close, None, ())

        bars: list[HistoricalMinuteBar] = []
        seen_starts: set[datetime] = set()
        for point in points:
            start, end = _minute_point_interval(point, trading_date)
            if start in seen_starts:
                raise ValueError("历史分时点位时间重复。")
            seen_starts.add(start)
            price = _milli_price(getattr(point, "price_milli", None), getattr(point, "price", None), tick)
            if price is None:
                continue
            if index_mode:
                volume_shares: Decimal | None = None
                amount: Decimal | None = None
            else:
                raw_vol = getattr(point, "volume", None)
                if raw_vol is None:
                    volume_shares = None
                    amount = None
                else:
                    volume_shares = Decimal(raw_vol) * 100
                    amount = _quantize(price * volume_shares, _CENT)
            bars.append(HistoricalMinuteBar(start, end, price, price, price, price, volume_shares, amount))
        bars.sort(key=lambda item: item.start)
        if not bars:
            return HistoricalIntraday(ident, trading_date, self._stamp(), "tick_series", prev_close, None, ())
        open_price = raw_open if raw_open is not None else bars[0].open
        return HistoricalIntraday(
            ident, trading_date, self._stamp(), "tick_series", prev_close, open_price, tuple(bars)
        )

    def intraday_bars(
        self,
        security: Security,
        trading_date: date,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> HistoricalIntraday:
        """
        读取指定证券单个历史交易日的升序 1 分钟序列；近期窗口优先读取原生 1 分钟 OHLC K 线，
        远期自动回退至按日 240 点历史分时接口，停牌或无交易日返回合法空序列。

        :param security: 目标沪深标的范围证券或参考指数身份。
        :param trading_date: 目标历史交易日（北京时间自然日）。
        :param deadline: 本次读取的绝对截止时点。
        :param stop: 可选协作停止信号。
        :return: 单日历史 1 分钟序列对象。
        :raises Rejected: 超时、日期不符、证券不受支持或上游失败时抛出。
        """
        code = market_symbol(security)
        ident = Security(security.market, security.code)
        tick = price_tick(ident)
        index_mode = is_index_security(ident)

        def collect(budget: Budget) -> HistoricalIntraday:
            self._preload_directory(ident, budget)
            recent = self._intraday_from_1m_bars(ident, code, trading_date, tick, index_mode=index_mode, budget=budget)
            if recent is not None:
                return recent
            return self._intraday_from_minutes_history(
                ident, code, trading_date, tick, index_mode=index_mode, budget=budget
            )

        return self._slot.run(deadline, collect, stop=stop)

    def _preload_directory(self, security: Security, budget: Budget) -> None:
        day = self.clock.now().astimezone(BEIJING).date()
        try:
            self._security_info(security, day, budget)
        except _DirectoryInvalid as exc:
            raise Rejected(exc.problem) from None

    def daily_bars_range(
        self,
        security: Security,
        start_date: date,
        end_date: date,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> HistoricalDailyBars:
        """
        分页读取指定证券在 `[start_date, end_date]` 区间（含起止日）的不复权历史日线，升序返回；
        普通 A 股无在市日线时自动尝试读取退市证券历史日线。

        :param security: 目标沪深标的范围证券或参考指数身份。
        :param start_date: 区间起始交易日（含）。
        :param end_date: 区间结束交易日（含）。
        :param deadline: 本次读取的绝对截止时点。
        :param stop: 可选协作停止信号。
        :return: 不复权历史日线区间对象。
        :raises Rejected: 区间非法、超时、证券不受支持或上游失败时抛出。
        """
        code = market_symbol(security)
        ident = Security(security.market, security.code)
        if start_date > end_date:
            raise Rejected(Problem("invalid", "历史日线起止日期无效。", subject=ident))
        tick = price_tick(ident)
        index_mode = is_index_security(ident)

        def collect(budget: Budget) -> HistoricalDailyBars:
            self._preload_directory(ident, budget)
            collected: dict[date, HistoricalDailyBar] = {}
            offset = 0
            total_fetched = 0
            while True:
                page = budget.read(
                    lambda start=offset: self._client.bars.get(
                        code,
                        period="day",
                        adjust="none",
                        start=start,
                        count=800,
                        all_pages=False,
                        bar_time="start",
                    )
                )
                check_identity(page, ident)
                if not page.bars:
                    break
                total_fetched += len(page.bars)
                reached_before_start = False
                for raw in reversed(page.bars):
                    day = _bar_date(raw)
                    if day < start_date:
                        reached_before_start = True
                        break
                    if day <= end_date:
                        if day in collected:
                            raise Rejected(Problem("read_failed", "历史日线日期重复。", subject=ident))
                        collected[day] = _historical_daily_bar(raw, day, tick, index_mode=index_mode)
                if reached_before_start or len(page.bars) < 800:
                    break
                offset += len(page.bars)

            delisted = False
            if not collected and total_fetched == 0 and is_ordinary_stock(ident):
                page = budget.read(lambda: self._client.delisted_bars.get(ident.code, period="day", all_pages=True))
                check_identity(page, ident)
                if page.bars:
                    delisted = True
                    for raw in page.bars:
                        day = _bar_date(raw)
                        if start_date <= day <= end_date:
                            if day in collected:
                                raise Rejected(Problem("read_failed", "退市历史日线日期重复。", subject=ident))
                            collected[day] = _historical_daily_bar(raw, day, tick, index_mode=False)

            ordered = tuple(collected[day] for day in sorted(collected))
            return HistoricalDailyBars(ident, start_date, end_date, self._stamp(), ordered, delisted=delisted)

        return self._slot.run(deadline, collect, stop=stop)

    def capital_changes(
        self,
        security: Security,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> CapitalChanges:
        """
        读取指定证券按生效除权日升序排列的除权除息与股本变动记录；参考指数返回空集合。

        :param security: 目标沪深标的范围证券或参考指数身份。
        :param deadline: 本次读取的绝对截止时点。
        :param stop: 可选协作停止信号。
        :return: 除权除息与股本变动记录集合。
        :raises Rejected: 超时、证券不受支持或上游失败时抛出。
        """
        code = market_symbol(security)
        ident = Security(security.market, security.code)
        if is_index_security(ident):
            if (stop is not None and stop.is_set()) or deadline <= self.clock.now():
                raise Rejected(Problem("timeout", "数据读取已截止。"))
            return CapitalChanges(ident, self._stamp(), ())

        def collect(budget: Budget) -> CapitalChanges:
            changes = budget.read(lambda: self._client.corporate.capital_changes(code))
            if changes is None:
                raise Rejected(Problem("read_failed", "除权除息响应为空。", subject=ident))
            check_identity(changes, ident)
            actions: list[CorporateAction] = []
            for row in changes.records:
                category = getattr(row, "category_raw", None)
                if category != 1 and category not in _SHARE_CHANGE_CATEGORIES:
                    continue
                check_identity(row, ident)
                ex_date = _date_value(getattr(row, "date", None))
                if ex_date is None:
                    raise ValueError("除权除息或股本变动记录缺少生效日期。")
                if category == 1:
                    actions.append(
                        CorporateAction(
                            ex_date=ex_date,
                            cash_dividend_per_10=_non_negative_decimal(getattr(row, "c1_value", None)),
                            bonus_shares_per_10=_non_negative_decimal(getattr(row, "c3_value", None)),
                            rights_shares_per_10=_non_negative_decimal(getattr(row, "c4_value", None)),
                            rights_price=_non_negative_decimal(getattr(row, "c2_value", None)),
                        )
                    )
                else:
                    circulating = _optional_positive_decimal(getattr(row, "c3_value", None))
                    total = _optional_positive_decimal(getattr(row, "c4_value", None))
                    if circulating is None and total is None:
                        continue
                    actions.append(
                        CorporateAction(
                            ex_date=ex_date,
                            circulating_shares_after=circulating,
                            total_shares_after=total,
                        )
                    )
            actions.sort(key=lambda item: item.ex_date)
            return CapitalChanges(ident, self._stamp(), tuple(actions))

        return self._slot.run(deadline, collect, stop=stop)

    def historical_trades(
        self,
        security: Security,
        trading_date: date,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> HistoricalTrades:
        """
        按需分页读取指定证券单个历史交易日的全天历史分笔成交明细，按真实先后顺序升序返回。
        自动过滤竞价试撮快照，区分 09:25 开盘竞价、连续竞价、15:00 收盘竞价与 15:05–15:30 盘后固定价格成交，
        并按证券最小报价单位（普通 A 股 0.01 元、场内 ETF 0.001 元）与整股/份（手数乘以 100）换算。

        :param security: 目标沪深标的范围证券或参考指数身份。
        :param trading_date: 目标历史交易日（北京时间自然日）。
        :param deadline: 本次读取的绝对截止时点。
        :param stop: 可选协作停止信号。
        :return: 当日按先后顺序排列的历史分笔成交对象。
        :raises Rejected: 无可用历史分笔或返回日期不符时抛出 `missing_input`，传输或协议异常抛出 `read_failed`/`timeout`。
        """
        code = market_symbol(security)
        ident = Security(security.market, security.code)
        tick = price_tick(ident)

        def collect(budget: Budget) -> HistoricalTrades:
            self._preload_directory(ident, budget)
            pages: list[Any] = []
            offset = 0
            previous_close: Decimal | None = None
            for _ in range(_HISTORICAL_TRADES_MAX_PAGES):
                page = budget.read(
                    lambda start=offset: self._client.trades.history_batch(
                        code, trading_date, start=start, count=_TRADE_PAGE_SIZE
                    )
                )
                if page is None:
                    raise Rejected(Problem("read_failed", "历史分笔响应为空。", subject=ident))
                check_identity(page, ident)
                page_day = _date_value(getattr(page, "trading_date", None))
                if page_day != trading_date:
                    raise Rejected(Problem("missing_input", "历史分笔返回交易日缺失或与请求日期不符。", subject=ident))
                if previous_close is None:
                    previous_close = _parse_positive_decimal(getattr(page, "price_base_raw_f32", None), tick)
                count = getattr(page, "count", None)
                if type(count) is not int or count < 0:
                    raise ValueError("历史分笔页记录数无效。")
                if count == 0:
                    break
                page_start = getattr(page, "start", None)
                if page_start is not None and (type(page_start) is not int or page_start != offset):
                    raise ValueError("历史分笔分页偏移量不符。")
                pages.append(page)
                offset += count
            else:
                raise Rejected(Problem("read_failed", "历史分笔分页超出上限。", subject=ident))

            ticks = _decode_trade_batch_pages(pages, trading_date, tick)
            if not ticks:
                raise Rejected(Problem("missing_input", "指定交易日无可用历史分笔成交明细。", subject=ident))
            return HistoricalTrades(ident, trading_date, self._stamp(), previous_close, ticks)

        return self._slot.run(deadline, collect, stop=stop)

    def _fetch_historical_limits_chunk(
        self,
        chunk: tuple[Security, ...],
        trading_date: date,
        budget: Budget,
    ) -> dict[Security, Prices]:
        by_code = {symbol(sec): sec for sec in chunk}
        codes = list(by_code)
        table = budget.read(lambda codes=codes: self._client.helpers.daily_price_limits(codes, trade_date=trading_date))
        rows = getattr(table, "rows", None)
        if rows is None:
            return {}
        parsed: dict[Security, Prices] = {}
        for row in rows:
            raw_code = getattr(row, "full_code", None)
            if not isinstance(raw_code, str):
                continue
            sec = by_code.get(raw_code.lower())
            if sec is None:
                continue
            parsed[sec] = _parse_historical_limit_row(row, sec, trading_date)
        return parsed

    def _read_historical_limits(
        self,
        eligible: tuple[Security, ...],
        trading_date: date,
        budget: Budget,
    ) -> dict[Security, Prices]:
        limits: dict[Security, Prices] = {}
        for offset in range(0, len(eligible), 80):
            chunk = eligible[offset : offset + 80]
            try:
                limits.update(self._fetch_historical_limits_chunk(chunk, trading_date, budget))
            except (Rejected, *self._errors.transport_errors):
                raise
            except self._historical_soft_errors:
                budget.remaining()
                if len(chunk) == 1:
                    continue
                for sec in chunk:
                    try:
                        limits.update(self._fetch_historical_limits_chunk((sec,), trading_date, budget))
                    except (Rejected, *self._errors.transport_errors):
                        raise
                    except self._historical_soft_errors:
                        budget.remaining()
        return limits

    def _read_historical_share_capital_from_changes(
        self,
        security: Security,
        trading_date: date,
        budget: Budget,
    ) -> tuple[Decimal | None, Decimal | None, bool]:
        code = symbol(security)
        try:
            changes = budget.read(lambda code=code: self._client.corporate.capital_changes(code))
            if changes is None:
                return None, None, False
            check_identity(changes, security)
            rows: list[tuple[date, Decimal | None, Decimal | None]] = []
            for row in changes.records:
                if getattr(row, "category_raw", None) not in _SHARE_CHANGE_CATEGORIES:
                    continue
                check_identity(row, security)
                ex_date = _date_value(getattr(row, "date", None))
                if ex_date is None:
                    raise ValueError("股本变动记录缺少生效日期。")
                circulating = _optional_positive_decimal(getattr(row, "c3_value", None))
                total = _optional_positive_decimal(getattr(row, "c4_value", None))
                if circulating is None and total is None:
                    continue
                rows.append((ex_date, total, circulating))
        except (Rejected, *self._errors.transport_errors):
            raise
        except self._historical_soft_errors:
            budget.remaining()
            return None, None, False

        rows.sort(key=lambda item: item[0])
        total_at: Decimal | None = None
        circulating_at: Decimal | None = None
        has_subsequent = False
        for ex_date, total, circulating in rows:
            if ex_date <= trading_date:
                if total is not None:
                    total_at = total
                if circulating is not None:
                    circulating_at = circulating
            else:
                has_subsequent = True
        need_fallback = (not has_subsequent) and (total_at is None or circulating_at is None)
        return total_at, circulating_at, need_fallback

    def _fetch_historical_finance_chunk(
        self,
        chunk: tuple[Security, ...],
        trading_date: date,
        budget: Budget,
    ) -> dict[Security, Prices]:
        codes = [symbol(sec) for sec in chunk]
        page = budget.read(lambda codes=codes: self._client.corporate.finance_batch(codes, on_missing="skip"))
        records = _indexed(page.records)
        parsed: dict[Security, Prices] = {}
        for sec in chunk:
            raw = records.get(sec)
            if raw is None:
                continue
            ipo_date = _date_value(getattr(raw, "ipo_date", None))
            if ipo_date is not None and trading_date < ipo_date:
                continue
            total = _optional_positive_decimal(getattr(raw, "total_shares", None))
            circulating = _optional_positive_decimal(getattr(raw, "circulating_shares", None))
            parsed[sec] = (total, circulating)
        return parsed

    def _read_historical_finance_fallback(
        self,
        targets: tuple[Security, ...],
        trading_date: date,
        budget: Budget,
    ) -> dict[Security, Prices]:
        fallback: dict[Security, Prices] = {}
        for offset in range(0, len(targets), 80):
            chunk = targets[offset : offset + 80]
            try:
                fallback.update(self._fetch_historical_finance_chunk(chunk, trading_date, budget))
            except (Rejected, *self._errors.transport_errors):
                raise
            except self._historical_soft_errors:
                budget.remaining()
                if len(chunk) == 1:
                    continue
                for sec in chunk:
                    try:
                        fallback.update(self._fetch_historical_finance_chunk((sec,), trading_date, budget))
                    except (Rejected, *self._errors.transport_errors):
                        raise
                    except self._historical_soft_errors:
                        budget.remaining()
        return fallback

    def _read_historical_opening_match(
        self,
        security: Security,
        trading_date: date,
        now_bj: datetime,
        budget: Budget,
    ) -> tuple[Decimal | None, int | None]:
        if datetime.combine(trading_date, time(9, 25), BEIJING) > now_bj:
            return None, None
        code = symbol(security)
        try:
            tick = budget.read(lambda code=code: self._client.trades.opening_match_history(code, trading_date))
            if tick is None:
                return None, None
            if hasattr(tick, "exchange") and hasattr(tick, "code"):
                check_identity(tick, security)
            if getattr(tick, "event_kind", None) == "auction_snapshot":
                return None, None
            if getattr(tick, "status_raw", None) == 8:
                return None, None
            if getattr(tick, "time_minutes", None) != 565:
                return None, None
            trade_dt = getattr(tick, "trade_datetime", None)
            tick_day = _date_value(getattr(tick, "trading_date", None))
            if trade_dt is not None:
                if not isinstance(trade_dt, datetime):
                    return None, None
                local = trade_dt.astimezone(BEIJING) if trade_dt.tzinfo is not None else trade_dt
                if local.date() != trading_date or (local.hour, local.minute) != (9, 25):
                    return None, None
            elif tick_day is not None:
                if tick_day != trading_date:
                    return None, None
            else:
                return None, None
            price = _auction_price(security, tick)
            volume = getattr(tick, "volume", None)
            shares = volume * 100 if type(volume) is int and volume >= 0 else None
            if price is None or shares is None:
                return None, None
            return price, shares
        except (Rejected, *self._errors.transport_errors):
            raise
        except self._historical_soft_errors:
            budget.remaining()
            return None, None

    def _read_historical_opening_unmatched(
        self,
        security: Security,
        trading_date: date,
        now_bj: datetime,
        budget: Budget,
    ) -> int | None:
        if datetime.combine(trading_date, time(9, 25), BEIJING) > now_bj:
            return None
        code = symbol(security)
        try:
            series = budget.read(lambda code=code: self._client.auctions.series(code, date=trading_date))
            if series is None:
                return None
            check_identity(series, security)
            series_day = _date_value(getattr(series, "trading_date", None))
            if series_day != trading_date:
                return None
            points = getattr(series, "points", None)
            if points is None:
                return None
            if trading_date == now_bj.date():
                now_seconds = now_bj.hour * 3600 + now_bj.minute * 60 + now_bj.second
                if any(
                    type(sec := getattr(pt, "time_seconds", None)) is int and sec > now_seconds + 60 for pt in points
                ):
                    return None
            morning_points = [
                pt
                for pt in points
                if type(sec := getattr(pt, "time_seconds", None)) is int
                and _OPEN_AUCTION_START_SECONDS <= sec <= _OPEN_AUCTION_END_SECONDS
            ]
            if not morning_points:
                return None
            final_point = max(enumerate(morning_points), key=lambda pair: (pair[1].time_seconds, pair[0]))[1]
            unmatched_lots = getattr(final_point, "unmatched_signed_raw", None)
            if type(unmatched_lots) is not int:
                return None
            return unmatched_lots * 100
        except (Rejected, *self._errors.transport_errors):
            raise
        except self._historical_soft_errors:
            budget.remaining()
            return None

    def _read_historical_money_flow(
        self,
        security: Security,
        trading_date: date,
        now_bj: datetime,
        budget: Budget,
    ) -> Decimal | None:
        if not is_ordinary_stock(security) or datetime.combine(trading_date, time(15), BEIJING) > now_bj:
            return None
        code = symbol(security)
        accepted_codes = {code, security.code}
        try:
            flow = budget.read(lambda code=code: self._client.money_flow.daily(code))
            if flow is not None:
                full = getattr(flow, "full_code", None)
                if isinstance(full, str):
                    if full.lower() != code:
                        raise ValueError("资金流证券身份不匹配。")
                else:
                    check_identity(flow, security)
                for row in getattr(flow, "records", ()):
                    if _date_value(getattr(row, "date", None)) == trading_date:
                        val = _parse_finite_decimal(getattr(row, "main_net", None))
                        if val is not None:
                            return val
                        break
        except (Rejected, *self._errors.transport_errors):
            raise
        except self._historical_soft_errors:
            budget.remaining()

        try:
            series = budget.read(lambda code=code: self._client.money_flow.history(code, days=60))
            if series is None:
                return None
            series_code = getattr(series, "code", None)
            if isinstance(series_code, str) and series_code.strip().lower() not in accepted_codes:
                return None
            for row in getattr(series, "rows", ()):
                if not isinstance(row, dict):
                    continue
                row_code = row.get("N002")
                if isinstance(row_code, str) and row_code.strip() and row_code.strip().lower() not in accepted_codes:
                    continue
                if _date_value(row.get("N001")) == trading_date:
                    return _parse_finite_decimal(row.get("N004"))
            return None
        except (Rejected, *self._errors.transport_errors):
            raise
        except self._historical_soft_errors:
            budget.remaining()
            return None

    def historical_day_facts(
        self,
        securities: tuple[Security, ...],
        trading_date: date,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> dict[Security, HistoricalDayFacts | Problem]:
        """
        批量读取指定历史交易日的可选逐日增强事实（历史涨跌停边界、历史每日股本、09:25 开盘竞价及已收盘日度主力净流入）。

        单个成员目录精度不符时逐项返回 `Problem("read_failed")`；单个增强子查询缺失或软失败仅留空对应字段，
        公共网络或超时故障整体抛出 `Rejected`。

        :param securities: 目标沪深标的范围证券或参考指数元组。
        :param trading_date: 目标历史交易日（北京时间自然日）。
        :param deadline: 本次读取的绝对截止时点。
        :param stop: 可选协作停止信号。
        :return: 每只请求证券对应的 `HistoricalDayFacts` 或 `Problem`。
        :raises Rejected: 证券不受支持、超时或公共传输失败时抛出。
        """
        securities = tuple(dict.fromkeys(Security(sec.market, sec.code) for sec in securities))
        for security in securities:
            market_symbol(security)
        if not securities:
            return {}

        def collect(budget: Budget) -> dict[Security, HistoricalDayFacts | Problem]:
            now_bj = self.clock.now().astimezone(BEIJING)
            day = now_bj.date()
            result: dict[Security, HistoricalDayFacts | Problem] = {}
            directory_info: dict[Security, _DirectoryInfo] = {}
            valid_securities: list[Security] = []
            for security in securities:
                try:
                    directory_info[security] = self._security_info(security, day, budget)
                except _DirectoryInvalid as exc:
                    result[security] = exc.problem
                    continue
                valid_securities.append(security)

            limit_eligible = tuple(
                sec for sec in valid_securities if _historical_limit_eligible(sec, directory_info[sec], trading_date)
            )
            limits_map = self._read_historical_limits(limit_eligible, trading_date, budget) if limit_eligible else {}

            shares_map: dict[Security, Prices] = {}
            finance_fallback_targets: list[Security] = []
            for security in valid_securities:
                if not is_ordinary_stock(security):
                    continue
                total, circulating, need_fallback = self._read_historical_share_capital_from_changes(
                    security, trading_date, budget
                )
                shares_map[security] = (total, circulating)
                if need_fallback:
                    finance_fallback_targets.append(security)

            if finance_fallback_targets:
                finance_map = self._read_historical_finance_fallback(
                    tuple(finance_fallback_targets), trading_date, budget
                )
                for sec, (fin_total, fin_circulating) in finance_map.items():
                    cur_total, cur_circulating = shares_map.get(sec, (None, None))
                    shares_map[sec] = (
                        cur_total if cur_total is not None else fin_total,
                        cur_circulating if cur_circulating is not None else fin_circulating,
                    )

            for security in valid_securities:
                upper, lower = limits_map.get(security, (None, None))
                total_shares, circulating_shares = shares_map.get(security, (None, None))
                if is_index_security(security):
                    opening_price: Decimal | None = None
                    opening_shares: int | None = None
                    opening_unmatched: int | None = None
                    daily_flow: Decimal | None = None
                else:
                    opening_price, opening_shares = self._read_historical_opening_match(
                        security, trading_date, now_bj, budget
                    )
                    opening_unmatched = self._read_historical_opening_unmatched(security, trading_date, now_bj, budget)
                    daily_flow = self._read_historical_money_flow(security, trading_date, now_bj, budget)
                result[security] = HistoricalDayFacts(
                    security,
                    trading_date,
                    self._stamp(),
                    upper_limit=upper,
                    lower_limit=lower,
                    total_shares=total_shares,
                    circulating_shares=circulating_shares,
                    opening_auction_price=opening_price,
                    opening_auction_shares=opening_shares,
                    opening_auction_unmatched_shares=opening_unmatched,
                    daily_main_net_inflow=daily_flow,
                )
            return result

        return self._slot.run(deadline, collect, stop=stop)
