import math
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from threading import Lock
from typing import Any

from tradedag_sdk import (
    Bar,
    CapitalChanges,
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
    Problem,
    Rejected,
    Security,
    Stamp,
    is_index_security,
    is_ordinary_stock,
    logger,
    price_tick,
)

from .transport import Budget
from .values import BEIJING, check_identity, number, symbol

type Prices = tuple[Decimal | None, Decimal | None]
type ShareCapitalPair = tuple[Decimal | None, Decimal | None]
type ShareChangeRow = tuple[date, ShareCapitalPair]
type FinanceShareRecord = tuple[date | None, ShareCapitalPair]

CENT = Decimal("0.01")
OPEN_AUCTION_START_SECONDS = 9 * 3600 + 15 * 60
OPEN_AUCTION_END_SECONDS = 9 * 3600 + 26 * 60
STAR_MARKET_CODE_PREFIX = "688"
CHINEXT_CODE_PREFIXES = ("300", "301")
CHINEXT_LIMIT_REFORM_DATE = date(2020, 8, 24)
RISK_WARNING_LIMIT_REFORM_DATE = date(2026, 7, 6)
RISK_WARNING_NAME_PREFIXES = ("ST", "*ST")

_BATCH_CHUNK_SIZE = 80
_CAPITAL_CHANGE_BATCH_SIZE = 75
_KLINE_PAGE_SIZE = 800
_ONE_MINUTE_MAX_PAGES = 30
_ONE_MINUTE_WINDOW_CALENDAR_DAYS = 90
_DAILY_MAX_PAGES = 200
_TRADE_PAGE_SIZE = 1800
_HISTORICAL_TRADES_MAX_PAGES = 100
_OPENING_MATCH_MINUTE = 9 * 60 + 25
_CLOSING_MATCH_MINUTE = 15 * 60
_AFTER_HOURS_START_MINUTE = 15 * 60 + 5
_AFTER_HOURS_END_MINUTE = 15 * 60 + 30
_AUCTION_SNAPSHOT_STATUS = 8
_AFTER_HOURS_FIXED_STATUS = 5
_SHARE_CHANGE_CATEGORIES = frozenset({2, 3, 5, 7, 8, 9, 10})
_MONEY_FLOW_HISTORY_DAYS = 60
_MONEY_FLOW_DAILY_MAX_AGE_DAYS = 15
_MONEY_FLOW_HISTORY_MAX_AGE_DAYS = 120
_MONEY_FLOW_DATE_KEY = "N001"
_MONEY_FLOW_CODE_KEY = "N002"
_MONEY_FLOW_MAIN_NET_KEY = "N004"
_HISTORICAL_ENTITY_CACHE_MAX_ENTRIES = 4096
_MEMBER_REJECT_CODES = frozenset({"read_failed", "missing_input", "history_short", "unsupported"})


class HistoricalEntityCache:
    """
    按 `(live_today, security)` 缓存历史逐日事实所需的股本变动与财务股本记录，受线程锁保护且容量有界。
    """

    def __init__(self, max_entries: int = _HISTORICAL_ENTITY_CACHE_MAX_ENTRIES) -> None:
        if max_entries <= 0:
            raise ValueError("缓存上限必须为正整数。")
        self._max_entries = max_entries
        self._lock = Lock()
        self._share_changes: OrderedDict[tuple[date, Security], tuple[ShareChangeRow, ...]] = OrderedDict()
        self._finance_shares: OrderedDict[tuple[date, Security], FinanceShareRecord] = OrderedDict()

    def get_share_changes(self, live_today: date, security: Security) -> tuple[ShareChangeRow, ...] | None:
        key = (live_today, security)
        with self._lock:
            cached = self._share_changes.get(key)
            if cached is not None:
                self._share_changes.move_to_end(key)
            return cached

    def put_share_changes(self, live_today: date, security: Security, rows: tuple[ShareChangeRow, ...]) -> None:
        key = (live_today, security)
        with self._lock:
            self._share_changes[key] = rows
            self._share_changes.move_to_end(key)
            while len(self._share_changes) > self._max_entries:
                self._share_changes.popitem(last=False)

    def get_finance_shares(self, live_today: date, security: Security) -> FinanceShareRecord | None:
        key = (live_today, security)
        with self._lock:
            cached = self._finance_shares.get(key)
            if cached is not None:
                self._finance_shares.move_to_end(key)
            return cached

    def put_finance_shares(self, live_today: date, security: Security, record: FinanceShareRecord) -> None:
        key = (live_today, security)
        with self._lock:
            self._finance_shares[key] = record
            self._finance_shares.move_to_end(key)
            while len(self._finance_shares) > self._max_entries:
                self._finance_shares.popitem(last=False)


@dataclass(frozen=True)
class DirectoryInfo:
    name: str | None
    ordinary_a_share: bool | None
    exchange_traded_etf: bool | None


class DirectoryInvalid(Exception):
    def __init__(self, problem: Problem) -> None:
        super().__init__(problem.message)
        self.problem = problem


def indexed_records(records: Any) -> dict[Security, Any]:
    return {Security(raw.exchange.upper(), raw.code): raw for raw in records}


def make_bar(raw: Any, start: datetime, end: datetime, complete: bool) -> Bar:
    """
    将上游 K 线记录转换为标准 `Bar`（手数乘以 100 换算为股/份，价格为零视为缺失）。
    """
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


def block_full_code(block: Any) -> str | None:
    """
    提取批量响应块的小写 `full_code`；缺少时由 `exchange` 与 `code` 组合，无效则返回 None。
    """
    full = getattr(block, "full_code", None)
    if isinstance(full, str) and full.strip():
        return full.strip().lower()
    exchange = getattr(block, "exchange", None)
    code = getattr(block, "code", None)
    if isinstance(exchange, str) and isinstance(code, str) and exchange.strip() and code.strip():
        return f"{exchange.strip().lower()}{code.strip().lower()}"
    return None


def index_batch_blocks(batch: Any) -> dict[str, Any]:
    """
    将包含 `blocks` 序列的上游批量响应按小写 `full_code`（或 `exchange`+`code`）建立索引。
    """
    by_full_code: dict[str, Any] = {}
    for block in getattr(batch, "blocks", ()) or ():
        key = block_full_code(block)
        if key is not None:
            by_full_code[key] = block
    return by_full_code


def quantize(value: Decimal, tick: Decimal) -> Decimal:
    return value.quantize(tick, ROUND_HALF_UP)


def parse_finite_decimal(value: Any) -> Decimal | None:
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


def parse_positive_decimal(value: Any, quantum: Decimal) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    if not decimal_value.is_finite() or decimal_value <= 0:
        return None
    quantized = quantize(decimal_value, quantum)
    return quantized if quantized > 0 else None


def parse_date_value(value: Any) -> date | None:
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


def has_preceding_morning_close(bars: Any) -> bool:
    if len(bars) < 2:
        return False
    prev_at = bars[-2].time.astimezone(BEIJING)
    last_at = bars[-1].time.astimezone(BEIJING)
    return prev_at.date() == last_at.date() and prev_at.time() == time(11, 30)


def _normalize_midday_close_alias(
    at: datetime,
    *,
    now_bj: datetime | None,
    is_latest: bool,
    preceded_by_morning_close: bool,
) -> datetime:
    if (
        is_latest
        and not preceded_by_morning_close
        and now_bj is not None
        and at.time() == time(13, 0)
        and at.date() == now_bj.date()
        and time(11, 29) <= now_bj.time() <= time(13, 1)
    ):
        return datetime.combine(at.date(), time(11, 30), BEIJING)
    return at


def bar_interval(
    raw: Any,
    period: str,
    *,
    now_bj: datetime | None = None,
    is_latest: bool = False,
    preceded_by_morning_close: bool = False,
) -> tuple[datetime, datetime]:
    at = raw.time.astimezone(BEIJING)
    if period == "day":
        return datetime.combine(at.date(), time(9, 30), BEIJING), datetime.combine(at.date(), time(15), BEIJING)
    # TDX 0x052d 原始分钟线时刻（eltdx bar_time="start" 透传）实际为周期右端点（如 1m 09:31–11:30、13:01–15:00）。
    # 午休时段 TDX 服务端会将当日上午最后一根收盘 K 线（11:30）临时标为 13:00，待午盘开市后恢复为 11:30。
    at = _normalize_midday_close_alias(
        at,
        now_bj=now_bj,
        is_latest=is_latest,
        preceded_by_morning_close=preceded_by_morning_close,
    )
    duration = int(period[:-1])
    start = at - timedelta(minutes=duration)
    for start_time, end_time in ((time(9, 30), time(11, 30)), (time(13), time(15))):
        session_start = datetime.combine(at.date(), start_time, BEIJING)
        session_end = datetime.combine(at.date(), end_time, BEIJING)
        if (
            session_start <= start
            and at <= session_end
            and not (start - session_start).total_seconds() % (duration * 60)
        ):
            return start, at
    raise ValueError("分钟 K 线超出周期交易区间。")


def auction_price(security: Security, tick: Any) -> Decimal | None:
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


def select_final_morning_auction_point(points: Any, *, max_time_seconds: int | None = None) -> Any | None:
    if max_time_seconds is not None and any(
        type(sec := getattr(pt, "time_seconds", None)) is int and sec > max_time_seconds for pt in points
    ):
        return None
    morning_points = [
        pt
        for pt in points
        if type(sec := getattr(pt, "time_seconds", None)) is int
        and OPEN_AUCTION_START_SECONDS <= sec <= OPEN_AUCTION_END_SECONDS
    ]
    if not morning_points:
        return None
    return max(enumerate(morning_points), key=lambda pair: (pair[1].time_seconds, pair[0]))[1]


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
        quantized = quantize(Decimal(milli) / Decimal(1000), tick)
        return quantized if quantized > 0 else None
    return parse_positive_decimal(fallback, tick)


def _bar_date(raw: Any) -> date:
    timestamp = raw.time
    if isinstance(timestamp, datetime):
        return timestamp.astimezone(BEIJING).date() if timestamp.tzinfo is not None else timestamp.date()
    raise ValueError("K 线记录缺少有效时间戳。")


def _decode_ohlc_bar_fields(
    raw: Any,
    tick: Decimal,
    *,
    index_mode: bool,
    label: str,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal | None, Decimal | None]:
    open_p = _milli_price(getattr(raw, "open_price_milli", None), getattr(raw, "open", None), tick)
    high_p = _milli_price(getattr(raw, "high_price_milli", None), getattr(raw, "high", None), tick)
    low_p = _milli_price(getattr(raw, "low_price_milli", None), getattr(raw, "low", None), tick)
    close_p = _milli_price(getattr(raw, "close_price_milli", None), getattr(raw, "close", None), tick)
    if open_p is None or high_p is None or low_p is None or close_p is None or low_p > high_p:
        raise ValueError(f"{label}价格无效。")
    lots = number(getattr(raw, "volume_lots", None))
    if lots is not None and (not lots.is_finite() or lots < 0):
        raise ValueError(f"{label}成交量无效。")
    volume_shares = None if index_mode or lots is None else lots * 100
    amount = number(getattr(raw, "amount", None))
    if amount is not None and (not amount.is_finite() or amount < 0):
        raise ValueError(f"{label}成交额无效。")
    return open_p, high_p, low_p, close_p, volume_shares, amount


def _historical_daily_bar(raw: Any, trading_date: date, tick: Decimal, *, index_mode: bool) -> HistoricalDailyBar:
    open_p, high_p, low_p, close_p, volume_shares, amount = _decode_ohlc_bar_fields(
        raw, tick, index_mode=index_mode, label="历史日线"
    )
    return HistoricalDailyBar(trading_date, open_p, high_p, low_p, close_p, volume_shares, amount)


def _historical_minute_bar(
    raw: Any,
    start: datetime,
    end: datetime,
    tick: Decimal,
    *,
    index_mode: bool,
) -> HistoricalMinuteBar:
    open_p, high_p, low_p, close_p, volume_shares, amount = _decode_ohlc_bar_fields(
        raw, tick, index_mode=index_mode, label="分钟 K 线"
    )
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


def _parse_share_change_row(row: Any, security: Security) -> tuple[date, ShareCapitalPair] | None:
    if getattr(row, "category_raw", None) not in _SHARE_CHANGE_CATEGORIES:
        return None
    check_identity(row, security)
    ex_date = parse_date_value(getattr(row, "date", None))
    if ex_date is None:
        raise ValueError("股本变动记录缺少生效日期。")
    circulating = _optional_positive_decimal(getattr(row, "c3_value", None))
    total = _optional_positive_decimal(getattr(row, "c4_value", None))
    if total is None and circulating is None:
        return None
    return ex_date, (total, circulating)


def _read_chunked_with_soft_fallback[T](
    targets: tuple[Security, ...],
    fetch_chunk: Callable[[tuple[Security, ...]], dict[Security, T]],
    *,
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
    chunk_size: int = _BATCH_CHUNK_SIZE,
) -> dict[Security, T]:
    collected: dict[Security, T] = {}
    for offset in range(0, len(targets), chunk_size):
        chunk = targets[offset : offset + chunk_size]
        budget.remaining()
        try:
            collected.update(fetch_chunk(chunk))
        except (Rejected, *transport_errors):
            raise
        except soft_errors:
            budget.remaining()
            if len(chunk) == 1:
                continue
            for sec in chunk:
                try:
                    collected.update(fetch_chunk((sec,)))
                except (Rejected, *transport_errors):
                    raise
                except soft_errors:
                    budget.remaining()
    return collected


@dataclass
class _OneMinuteAccumulator:
    trading_date: date
    day_bars: list[HistoricalMinuteBar]
    seen_starts: set[datetime]
    seen_newer: bool = False
    seen_older: bool = False
    prev_close: Decimal | None = None
    first_raw: Any = None
    earliest_day: date | None = None
    next_offset: int = 0

    @property
    def exhausted_window(self) -> bool:
        return (
            not self.day_bars
            and self.earliest_day is not None
            and ((self.earliest_day - self.trading_date).days > _ONE_MINUTE_WINDOW_CALENDAR_DAYS)
        )

    def build(self, ident: Security, stamp_factory: Callable[[], Stamp]) -> HistoricalIntraday | None:
        if not self.seen_older:
            return None
        if self.day_bars:
            bars = tuple(reversed(self.day_bars))
            prev_close = self.prev_close
            if prev_close is None and self.first_raw is not None:
                prev_close = _milli_price(
                    getattr(self.first_raw, "last_close_price_milli", None), None, price_tick(ident)
                )
            return HistoricalIntraday(
                ident,
                self.trading_date,
                stamp_factory(),
                "ohlc",
                prev_close,
                bars[0].open,
                bars,
            )
        if self.seen_newer:
            return HistoricalIntraday(ident, self.trading_date, stamp_factory(), "ohlc", self.prev_close, None, ())
        return None


def _accumulate_1m_page(
    acc: _OneMinuteAccumulator,
    page: Any,
    *,
    ident: Security,
    now_bj: datetime,
    tick: Decimal,
    index_mode: bool,
) -> None:
    offset = acc.next_offset
    check_identity(page, ident)
    bars_raw = page.bars
    if not bars_raw:
        return
    preceded_by_morning_close = offset == 0 and has_preceding_morning_close(bars_raw)
    for idx, raw in enumerate(reversed(bars_raw)):
        start, end = bar_interval(
            raw,
            "1m",
            now_bj=now_bj,
            is_latest=(offset == 0 and idx == 0),
            preceded_by_morning_close=preceded_by_morning_close,
        )
        bar_day = start.date()
        acc.earliest_day = bar_day
        if bar_day > acc.trading_date:
            acc.seen_newer = True
            continue
        if bar_day == acc.trading_date:
            if start in acc.seen_starts:
                raise Rejected(Problem("read_failed", "1 分钟 K 线时间重复。", subject=ident))
            acc.seen_starts.add(start)
            acc.day_bars.append(_historical_minute_bar(raw, start, end, tick, index_mode=index_mode))
            acc.first_raw = raw
            continue
        acc.seen_older = True
        acc.prev_close = _milli_price(getattr(raw, "close_price_milli", None), getattr(raw, "close", None), tick)
        break
    acc.next_offset += len(bars_raw)


def _batch_pages_map(raw: Any, securities: tuple[Security, ...]) -> dict[Security, Any]:
    if not isinstance(raw, dict):
        return {}
    mapped: dict[Security, Any] = {}
    by_code = {f"{sec.market.lower()}{sec.code}": sec for sec in securities}
    for key, value in raw.items():
        sec = by_code.get(str(key).lower())
        if sec is not None and value is not None:
            mapped[sec] = value
    return mapped


def _fetch_bars_chunk(
    client: Any,
    chunk: tuple[Security, ...],
    *,
    period: str,
    adjust: str,
    offset: int,
    count: int,
    budget: Budget,
    stamps: dict[Security, Stamp] | None = None,
    stamp_factory: Callable[[], Stamp] | None = None,
) -> dict[Security, Any]:
    codes = [f"{sec.market.lower()}{sec.code}" for sec in chunk]
    target: str | list[str] = codes[0] if len(chunk) == 1 else codes
    raw = budget.read(
        lambda: client.bars.get(
            target,
            period=period,
            adjust=adjust,
            start=offset,
            count=count,
            all_pages=False,
            bar_time="start",
        )
    )
    if stamps is not None and stamp_factory is not None:
        received = stamp_factory()
        for sec in chunk:
            stamps[sec] = received
    if len(chunk) == 1:
        return {chunk[0]: raw} if raw is not None else {}
    return _batch_pages_map(raw, chunk)


def _fetch_delisted_bars_chunk(
    client: Any,
    chunk: tuple[Security, ...],
    *,
    offset: int,
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    target: str | list[str] = codes[0] if len(chunk) == 1 else codes
    raw = budget.read(
        lambda: client.delisted_bars.get(
            target,
            period="day",
            start=offset,
            count=_KLINE_PAGE_SIZE,
        )
    )
    if len(chunk) == 1:
        return {chunk[0]: raw} if raw is not None else {}
    return _batch_pages_map(raw, chunk)


def _fetch_intraday_chunk_pages(
    client: Any,
    chunk: tuple[Security, ...],
    *,
    offset: int,
    trading_date: date,
    use_minutes: bool,
    budget: Budget,
) -> dict[Security, Any]:
    if not use_minutes:
        return _fetch_bars_chunk(
            client,
            chunk,
            period="1m",
            adjust="none",
            offset=offset,
            count=_KLINE_PAGE_SIZE,
            budget=budget,
        )
    codes = [f"{sec.market.lower()}{sec.code}" for sec in chunk]
    target: str | list[str] = codes[0] if len(chunk) == 1 else codes
    raw = budget.read(lambda: client.minutes.history(target, trading_date))
    if len(chunk) == 1:
        return {chunk[0]: raw} if raw is not None else {}
    return _batch_pages_map(raw, chunk)


def _read_intraday_1m_batches(
    client: Any,
    securities: tuple[Security, ...],
    *,
    trading_date: date,
    now_bj: datetime,
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> tuple[dict[Security, HistoricalIntraday], dict[Security, Problem], list[Security]]:
    resolved: dict[Security, HistoricalIntraday] = {}
    failed: dict[Security, Problem] = {}
    accs: dict[Security, _OneMinuteAccumulator] = {}
    minutes_only: set[Security] = set()
    pending = list(securities)
    for _ in range(_ONE_MINUTE_MAX_PAGES):
        if not pending:
            break
        offsets = {sec: accs[sec].next_offset for sec in pending if sec in accs}
        grouped: dict[int, list[Security]] = {}
        for sec in pending:
            grouped.setdefault(offsets.get(sec, 0), []).append(sec)
        pages: dict[Security, Any] = {}
        for offset, group in grouped.items():
            pages.update(
                _read_chunked_with_soft_fallback(
                    tuple(group),
                    lambda chunk, offset=offset: _fetch_intraday_chunk_pages(
                        client,
                        chunk,
                        offset=offset,
                        trading_date=trading_date,
                        use_minutes=False,
                        budget=budget,
                    ),
                    budget=budget,
                    transport_errors=transport_errors,
                    soft_errors=soft_errors,
                )
            )
        next_pending: list[Security] = []
        for sec in pending:
            budget.remaining()
            acc = accs.get(sec)
            if acc is None:
                acc = _OneMinuteAccumulator(trading_date, [], set())
                accs[sec] = acc
            try:
                page = pages.get(sec)
                if page is None:
                    minutes_only.add(sec)
                    continue
                if not getattr(page, "bars", ()):
                    check_identity(page, sec)
                    built = acc.build(sec, stamp_factory)
                    if built is not None:
                        resolved[sec] = built
                    else:
                        minutes_only.add(sec)
                    continue
                _accumulate_1m_page(
                    acc,
                    page,
                    ident=sec,
                    now_bj=now_bj,
                    tick=price_tick(sec),
                    index_mode=is_index_security(sec),
                )
                if acc.seen_older:
                    built = acc.build(sec, stamp_factory)
                    if built is not None:
                        resolved[sec] = built
                    else:
                        minutes_only.add(sec)
                    continue
                if acc.exhausted_window:
                    minutes_only.add(sec)
                    continue
                next_pending.append(sec)
            except Rejected as exc:
                if exc.problem.code not in _MEMBER_REJECT_CODES:
                    raise
                failed[sec] = replace(exc.problem, subject=exc.problem.subject or sec)
            except transport_errors:
                raise
            except soft_errors:
                failed[sec] = Problem("read_failed", "历史分时解析失败。", subject=sec)
        pending = [sec for sec in next_pending if sec not in resolved and sec not in failed and sec not in minutes_only]
    fallback = [sec for sec in securities if sec in pending or sec in minutes_only]
    return resolved, failed, fallback


def _read_intraday_minutes_batches(
    client: Any,
    securities: tuple[Security, ...],
    *,
    trading_date: date,
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> tuple[dict[Security, HistoricalIntraday], dict[Security, Problem]]:
    resolved: dict[Security, HistoricalIntraday] = {}
    failed: dict[Security, Problem] = {}
    pages = _read_chunked_with_soft_fallback(
        securities,
        lambda chunk: _fetch_intraday_chunk_pages(
            client,
            chunk,
            offset=0,
            trading_date=trading_date,
            use_minutes=True,
            budget=budget,
        ),
        budget=budget,
        transport_errors=transport_errors,
        soft_errors=soft_errors,
    )
    for sec in securities:
        budget.remaining()
        try:
            series = pages.get(sec)
            if series is None:
                raise Rejected(Problem("read_failed", "历史分时响应为空。", subject=sec))
            resolved[sec] = _intraday_from_minutes_series(
                series,
                ident=sec,
                trading_date=trading_date,
                tick=price_tick(sec),
                index_mode=is_index_security(sec),
                stamp_factory=stamp_factory,
            )
        except Rejected as exc:
            if exc.problem.code != "read_failed":
                raise
            failed[sec] = replace(exc.problem, subject=exc.problem.subject or sec)
        except transport_errors:
            raise
        except soft_errors:
            failed[sec] = Problem("read_failed", "历史分时解析失败。", subject=sec)
    return resolved, failed


def _intraday_from_minutes_series(
    series: Any,
    *,
    ident: Security,
    trading_date: date,
    tick: Decimal,
    index_mode: bool,
    stamp_factory: Callable[[], Stamp],
) -> HistoricalIntraday:
    if series is None:
        raise Rejected(Problem("read_failed", "历史分时响应为空。", subject=ident))
    check_identity(series, ident)
    series_day = parse_date_value(getattr(series, "trading_date", None))
    if series_day != trading_date:
        raise Rejected(Problem("read_failed", "历史分时返回交易日与请求日期不符。", subject=ident))
    prev_close = parse_positive_decimal(getattr(series, "prev_close", None), tick)
    raw_open = parse_positive_decimal(getattr(series, "open_price", None), tick)
    points = getattr(series, "points", ())
    if not points:
        return HistoricalIntraday(ident, trading_date, stamp_factory(), "tick_series", prev_close, None, ())
    if not index_mode:
        volumes = [getattr(point, "volume", None) for point in points]
        for volume in volumes:
            if volume is not None and (type(volume) is not int or volume < 0):
                raise ValueError("历史分时成交量格式无效。")
        non_null_volumes = [volume for volume in volumes if volume is not None]
        if non_null_volumes and all(volume == 0 for volume in non_null_volumes):
            return HistoricalIntraday(ident, trading_date, stamp_factory(), "tick_series", prev_close, None, ())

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
                amount = quantize(price * volume_shares, CENT)
        bars.append(HistoricalMinuteBar(start, end, price, price, price, price, volume_shares, amount))
    bars.sort(key=lambda item: item.start)
    if not bars:
        return HistoricalIntraday(ident, trading_date, stamp_factory(), "tick_series", prev_close, None, ())
    return HistoricalIntraday(
        ident,
        trading_date,
        stamp_factory(),
        "tick_series",
        prev_close,
        raw_open,
        tuple(bars),
    )


def read_intraday_bars(
    client: Any,
    *,
    securities: tuple[Security, ...],
    trading_date: date,
    now_bj: datetime,
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> dict[Security, HistoricalIntraday | Problem]:
    """
    批量读取指定交易日的升序 1 分钟历史序列，单元素调用传标量，成员级故障以 `Problem` 隔离。
    """
    if (now_bj.date() - trading_date).days > _ONE_MINUTE_WINDOW_CALENDAR_DAYS:
        resolved, failed = _read_intraday_minutes_batches(
            client,
            securities,
            trading_date=trading_date,
            stamp_factory=stamp_factory,
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
        )
    else:
        resolved, failed, fallback = _read_intraday_1m_batches(
            client,
            securities,
            trading_date=trading_date,
            now_bj=now_bj,
            stamp_factory=stamp_factory,
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
        )
        if fallback:
            fallback_resolved, fallback_failed = _read_intraday_minutes_batches(
                client,
                tuple(fallback),
                trading_date=trading_date,
                stamp_factory=stamp_factory,
                budget=budget,
                transport_errors=transport_errors,
                soft_errors=soft_errors,
            )
            resolved.update(fallback_resolved)
            for sec in fallback:
                failed.pop(sec, None)
                if sec in fallback_failed:
                    failed[sec] = fallback_failed[sec]

    result: dict[Security, HistoricalIntraday | Problem] = {}
    for sec in securities:
        if sec in resolved:
            result[sec] = resolved[sec]
        elif sec in failed:
            result[sec] = failed[sec]
        else:
            result[sec] = Problem("read_failed", "历史分时未返回有效数据。", subject=sec)
    return result


def _consume_daily_bars_page(
    page: Any,
    collected: dict[date, HistoricalDailyBar],
    *,
    security: Security,
    start_date: date,
    end_date: date,
    tick: Decimal,
    index_mode: bool,
    duplicate_message: str,
) -> bool:
    for raw in reversed(page.bars):
        day = _bar_date(raw)
        if day < start_date:
            return True
        if day <= end_date:
            if day in collected:
                raise Rejected(Problem("read_failed", duplicate_message, subject=security))
            collected[day] = _historical_daily_bar(raw, day, tick, index_mode=index_mode)
    return False


def _read_delisted_daily_bars_batch(
    client: Any,
    securities: tuple[Security, ...],
    *,
    start_date: date,
    end_date: date,
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> dict[Security, HistoricalDailyBars | Problem]:
    collected: dict[Security, dict[date, HistoricalDailyBar]] = {sec: {} for sec in securities}
    delisted: dict[Security, bool] = dict.fromkeys(securities, False)
    offsets: dict[Security, int] = dict.fromkeys(securities, 0)
    result: dict[Security, HistoricalDailyBars | Problem] = {}
    pending = list(securities)
    for _ in range(_DAILY_MAX_PAGES):
        if not pending:
            break
        grouped: dict[int, list[Security]] = {}
        for sec in pending:
            grouped.setdefault(offsets[sec], []).append(sec)
        pages: dict[Security, Any] = {}
        for offset, group in grouped.items():
            pages.update(
                _read_chunked_with_soft_fallback(
                    tuple(group),
                    lambda chunk, offset=offset: _fetch_delisted_bars_chunk(
                        client, chunk, offset=offset, budget=budget
                    ),
                    budget=budget,
                    transport_errors=transport_errors,
                    soft_errors=soft_errors,
                )
            )
        next_pending: list[Security] = []
        for sec in pending:
            budget.remaining()
            page = pages.get(sec)
            if page is None:
                if not delisted[sec]:
                    result[sec] = HistoricalDailyBars(sec, start_date, end_date, stamp_factory(), (), delisted=False)
                else:
                    result[sec] = Problem("read_failed", "退市历史日线读取失败。", subject=sec)
                continue
            try:
                check_identity(page, sec)
                if not page.bars:
                    ordered = tuple(collected[sec][day] for day in sorted(collected[sec]))
                    result[sec] = HistoricalDailyBars(
                        sec, start_date, end_date, stamp_factory(), ordered, delisted=delisted[sec]
                    )
                    continue
                delisted[sec] = True
                reached_before_start = _consume_daily_bars_page(
                    page,
                    collected[sec],
                    security=sec,
                    start_date=start_date,
                    end_date=end_date,
                    tick=price_tick(sec),
                    index_mode=False,
                    duplicate_message="退市历史日线日期重复。",
                )
                if reached_before_start:
                    ordered = tuple(collected[sec][day] for day in sorted(collected[sec]))
                    result[sec] = HistoricalDailyBars(
                        sec, start_date, end_date, stamp_factory(), ordered, delisted=True
                    )
                    continue
                offsets[sec] += len(page.bars)
                next_pending.append(sec)
            except Rejected as exc:
                if exc.problem.code not in _MEMBER_REJECT_CODES:
                    raise
                result[sec] = replace(exc.problem, subject=exc.problem.subject or sec)
            except transport_errors:
                raise
            except soft_errors:
                result[sec] = Problem("read_failed", "退市历史日线解析失败。", subject=sec)
        pending = next_pending
    for sec in pending:
        result[sec] = Problem("read_failed", "退市历史日线分页超出上限。", subject=sec)
    return result


def read_daily_bars_range(
    client: Any,
    *,
    securities: tuple[Security, ...],
    start_date: date,
    end_date: date,
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> dict[Security, HistoricalDailyBars | Problem]:
    """
    批量分页读取 `[start_date, end_date]` 闭区间不复权历史日线；无在市日线的普通 A 股批量回退退市历史日线。
    """
    collected: dict[Security, dict[date, HistoricalDailyBar]] = {sec: {} for sec in securities}
    total_fetched: dict[Security, int] = dict.fromkeys(securities, 0)
    offsets: dict[Security, int] = dict.fromkeys(securities, 0)
    result: dict[Security, HistoricalDailyBars | Problem] = {}
    delisted_candidates: list[Security] = []
    pending = list(securities)
    for _ in range(_DAILY_MAX_PAGES):
        if not pending:
            break
        grouped: dict[int, list[Security]] = {}
        for sec in pending:
            grouped.setdefault(offsets[sec], []).append(sec)
        pages: dict[Security, Any] = {}
        for offset, group in grouped.items():
            pages.update(
                _read_chunked_with_soft_fallback(
                    tuple(group),
                    lambda chunk, offset=offset: _fetch_bars_chunk(
                        client,
                        chunk,
                        period="day",
                        adjust="none",
                        offset=offset,
                        count=_KLINE_PAGE_SIZE,
                        budget=budget,
                    ),
                    budget=budget,
                    transport_errors=transport_errors,
                    soft_errors=soft_errors,
                )
            )
        next_pending: list[Security] = []
        for sec in pending:
            budget.remaining()
            page = pages.get(sec)
            if page is None:
                result[sec] = Problem("read_failed", "历史日线读取失败。", subject=sec)
                continue
            try:
                check_identity(page, sec)
                if not page.bars:
                    if not collected[sec] and total_fetched[sec] == 0 and is_ordinary_stock(sec):
                        delisted_candidates.append(sec)
                    else:
                        ordered = tuple(collected[sec][day] for day in sorted(collected[sec]))
                        result[sec] = HistoricalDailyBars(
                            sec, start_date, end_date, stamp_factory(), ordered, delisted=False
                        )
                    continue
                total_fetched[sec] += len(page.bars)
                reached_before_start = _consume_daily_bars_page(
                    page,
                    collected[sec],
                    security=sec,
                    start_date=start_date,
                    end_date=end_date,
                    tick=price_tick(sec),
                    index_mode=is_index_security(sec),
                    duplicate_message="历史日线日期重复。",
                )
                if reached_before_start:
                    ordered = tuple(collected[sec][day] for day in sorted(collected[sec]))
                    result[sec] = HistoricalDailyBars(
                        sec, start_date, end_date, stamp_factory(), ordered, delisted=False
                    )
                    continue
                offsets[sec] += len(page.bars)
                next_pending.append(sec)
            except Rejected as exc:
                if exc.problem.code not in _MEMBER_REJECT_CODES:
                    raise
                result[sec] = replace(exc.problem, subject=exc.problem.subject or sec)
            except transport_errors:
                raise
            except soft_errors:
                result[sec] = Problem("read_failed", "历史日线解析失败。", subject=sec)
        pending = next_pending
    for sec in pending:
        result[sec] = Problem("read_failed", "历史日线分页超出上限。", subject=sec)
    if delisted_candidates:
        result.update(
            _read_delisted_daily_bars_batch(
                client,
                tuple(delisted_candidates),
                start_date=start_date,
                end_date=end_date,
                stamp_factory=stamp_factory,
                budget=budget,
                transport_errors=transport_errors,
                soft_errors=soft_errors,
            )
        )
    return {sec: result[sec] for sec in securities}


def read_histories(
    client: Any,
    *,
    securities: tuple[Security, ...],
    spec: InputSpec,
    adjust: str,
    as_of: datetime,
    now_fn: Callable[[], datetime],
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> dict[Security, History | Problem]:
    """
    按 offset 与请求根数分组批量分页读取实际 K 线，保留进行中 K 线首页采集时点，单只不足返回 `history_short`。
    """
    as_of_bj = as_of.astimezone(BEIJING)
    target = spec.window
    rows: dict[Security, list[Bar]] = {sec: [] for sec in securities}
    offsets: dict[Security, int] = dict.fromkeys(securities, 0)
    live_stamps: dict[Security, Stamp] = {}
    result: dict[Security, History | Problem] = {}
    pending = list(securities)
    while pending:
        grouped: dict[tuple[int, int], list[Security]] = {}
        for sec in pending:
            offset = offsets[sec]
            count = min(_KLINE_PAGE_SIZE, target - len(rows[sec])) if not offset or rows[sec] else _KLINE_PAGE_SIZE
            grouped.setdefault((offset, count), []).append(sec)
        pages: dict[Security, Any] = {}
        group_stamps: dict[Security, Stamp] = {}
        for (offset, count), group in grouped.items():
            pages.update(
                _read_chunked_with_soft_fallback(
                    tuple(group),
                    lambda chunk, offset=offset, count=count, stamps=group_stamps: _fetch_bars_chunk(
                        client,
                        chunk,
                        period=spec.period,
                        adjust=adjust,
                        offset=offset,
                        count=count,
                        budget=budget,
                        stamps=stamps,
                        stamp_factory=stamp_factory,
                    ),
                    budget=budget,
                    transport_errors=transport_errors,
                    soft_errors=soft_errors,
                )
            )
        next_pending: list[Security] = []
        for sec in pending:
            budget.remaining()
            page = pages.get(sec)
            if page is None:
                result[sec] = Problem("read_failed", "实际 K 线读取失败。", subject=sec)
                continue
            try:
                check_identity(page, sec)
                if not page.bars:
                    result[sec] = Problem("history_short", "实际 K 线根数不足。", subject=sec)
                    continue
                received = group_stamps.get(sec) or stamp_factory()
                page_now_bj = received.received_at.astimezone(BEIJING)
                offset = offsets[sec]
                preceded_by_morning_close = offset == 0 and has_preceding_morning_close(page.bars)
                for idx, raw in enumerate(reversed(page.bars)):
                    start, end = bar_interval(
                        raw,
                        spec.period,
                        now_bj=page_now_bj,
                        is_latest=(offset == 0 and idx == 0),
                        preceded_by_morning_close=preceded_by_morning_close,
                    )
                    complete = end <= as_of_bj
                    if complete or (spec.include_in_progress and start <= as_of_bj < end and now_fn() < end):
                        if not complete:
                            live_stamps[sec] = received
                        rows[sec].append(make_bar(raw, start, end, complete))
                        if len(rows[sec]) == target:
                            break
                offsets[sec] = offset + len(page.bars)
                if len(rows[sec]) == target:
                    evidence = live_stamps.get(sec) or stamp_factory()
                    result[sec] = History(sec, spec, evidence, tuple(reversed(rows[sec])))
                else:
                    next_pending.append(sec)
            except Rejected as exc:
                if exc.problem.code not in _MEMBER_REJECT_CODES:
                    raise
                result[sec] = replace(exc.problem, subject=exc.problem.subject or sec)
            except transport_errors:
                raise
            except soft_errors:
                result[sec] = Problem("read_failed", "实际 K 线解析失败。", subject=sec)
        pending = next_pending
    return {sec: result[sec] for sec in securities}


def _parse_capital_change_block(block: Any, security: Security) -> tuple[CorporateAction, ...]:
    check_identity(block, security)
    actions: list[CorporateAction] = []
    for row in block.records:
        category = getattr(row, "category_raw", None)
        if category == 1:
            check_identity(row, security)
            ex_date = parse_date_value(getattr(row, "date", None))
            if ex_date is None:
                raise ValueError("除权除息记录缺少生效日期。")
            actions.append(
                CorporateAction(
                    ex_date=ex_date,
                    cash_dividend_per_10=_non_negative_decimal(getattr(row, "c1_value", None)),
                    bonus_shares_per_10=_non_negative_decimal(getattr(row, "c3_value", None)),
                    rights_shares_per_10=_non_negative_decimal(getattr(row, "c4_value", None)),
                    rights_price=_non_negative_decimal(getattr(row, "c2_value", None)),
                )
            )
            continue
        parsed = _parse_share_change_row(row, security)
        if parsed is None:
            continue
        ex_date, (total, circulating) = parsed
        actions.append(
            CorporateAction(
                ex_date=ex_date,
                circulating_shares_after=circulating,
                total_shares_after=total,
            )
        )
    actions.sort(key=lambda item: item.ex_date)
    return tuple(actions)


def read_capital_changes(
    client: Any,
    *,
    securities: tuple[Security, ...],
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> dict[Security, CapitalChanges | Problem]:
    """
    按每批最多 75 只（单只传标量）批量读取除权除息与股本变动记录；参考指数返回空集合。
    """
    result: dict[Security, CapitalChanges | Problem] = {}
    targets: list[Security] = []
    for sec in securities:
        if is_index_security(sec):
            result[sec] = CapitalChanges(sec, stamp_factory(), ())
        else:
            targets.append(sec)
    if targets:
        raw_blocks = _read_chunked_with_soft_fallback(
            tuple(targets),
            lambda chunk: _fetch_share_changes_chunk(client, chunk, budget),
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
            chunk_size=_CAPITAL_CHANGE_BATCH_SIZE,
        )
        for sec in targets:
            budget.remaining()
            block = raw_blocks.get(sec)
            if block is None:
                result[sec] = Problem("read_failed", "除权除息响应为空。", subject=sec)
                continue
            try:
                actions = _parse_capital_change_block(block, sec)
            except Rejected as exc:
                if exc.problem.code not in _MEMBER_REJECT_CODES:
                    raise
                result[sec] = replace(exc.problem, subject=exc.problem.subject or sec)
            except transport_errors:
                raise
            except soft_errors:
                result[sec] = Problem("read_failed", "除权除息解析失败。", subject=sec)
            else:
                result[sec] = CapitalChanges(sec, stamp_factory(), actions)
    return {sec: result[sec] for sec in securities}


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


def read_historical_trades(
    client: Any,
    *,
    security: Security,
    code: str,
    trading_date: date,
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
) -> HistoricalTrades:
    tick = price_tick(security)
    pages: list[Any] = []
    offset = 0
    previous_close: Decimal | None = None
    for _ in range(_HISTORICAL_TRADES_MAX_PAGES):
        page = budget.read(
            lambda start=offset: client.trades.history_batch(code, trading_date, start=start, count=_TRADE_PAGE_SIZE)
        )
        if page is None:
            raise Rejected(Problem("read_failed", "历史分笔响应为空。", subject=security))
        check_identity(page, security)
        page_day = parse_date_value(getattr(page, "trading_date", None))
        if page_day != trading_date:
            raise Rejected(Problem("missing_input", "历史分笔返回交易日缺失或与请求日期不符。", subject=security))
        if previous_close is None:
            previous_close = parse_positive_decimal(getattr(page, "price_base_raw_f32", None), tick)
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
        raise Rejected(Problem("read_failed", "历史分笔分页超出上限。", subject=security))

    ticks = _decode_trade_batch_pages(pages, trading_date, tick)
    if not ticks:
        raise Rejected(Problem("missing_input", "指定交易日无可用历史分笔成交明细。", subject=security))
    return HistoricalTrades(
        security,
        trading_date,
        stamp_factory(),
        previous_close,
        ticks,
        timestamp_precision="minute",
    )


def _historical_limit_eligible(security: Security, info: DirectoryInfo, trading_date: date) -> bool:
    if not is_ordinary_stock(security) or info.ordinary_a_share is False:
        return False
    label = (info.name or "").strip().upper()
    if label:
        risk = label.startswith(RISK_WARNING_NAME_PREFIXES)
        if "退" in label or (not risk and label.startswith("S")):
            return False
    if security.code.startswith(STAR_MARKET_CODE_PREFIX):
        return True
    if security.code.startswith(CHINEXT_CODE_PREFIXES):
        return trading_date >= CHINEXT_LIMIT_REFORM_DATE
    return trading_date >= RISK_WARNING_LIMIT_REFORM_DATE


def _parse_historical_limit_row(row: Any, security: Security, trading_date: date) -> Prices:
    if parse_date_value(getattr(row, "trade_date", None)) != trading_date:
        return None, None
    status = getattr(row, "limit_status", None)
    if status is not None and status != "normal":
        return None, None
    row_name = getattr(row, "name", None)
    if isinstance(row_name, str) and "退" in row_name:
        return None, None
    tick = price_tick(security)
    upper = parse_positive_decimal(getattr(row, "limit_up_price", None), tick)
    lower = parse_positive_decimal(getattr(row, "limit_down_price", None), tick)
    if upper is None or lower is None or lower > upper:
        return None, None
    return upper, lower


def _fetch_historical_limits_chunk(
    client: Any,
    chunk: tuple[Security, ...],
    trading_date: date,
    budget: Budget,
) -> dict[Security, Prices]:
    by_code = {symbol(sec): sec for sec in chunk}
    codes = list(by_code)
    table = budget.read(lambda codes=codes: client.helpers.daily_price_limits(codes, trade_date=trading_date))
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


def _share_capital_at_date(rows: tuple[ShareChangeRow, ...], trading_date: date) -> tuple[ShareCapitalPair, bool]:
    total_at: Decimal | None = None
    circulating_at: Decimal | None = None
    has_subsequent = False
    for ex_date, (total, circulating) in rows:
        if ex_date <= trading_date:
            if total is not None:
                total_at = total
            if circulating is not None:
                circulating_at = circulating
        else:
            has_subsequent = True
    need_fallback = (not has_subsequent) and (total_at is None or circulating_at is None)
    return (total_at, circulating_at), need_fallback


def _fetch_share_changes_chunk(
    client: Any,
    chunk: tuple[Security, ...],
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    if len(chunk) == 1:
        raw = budget.read(lambda code=codes[0]: client.corporate.capital_changes(code))
        return {chunk[0]: raw} if raw is not None else {}
    batch = budget.read(lambda codes=codes: client.corporate.capital_changes(codes))
    if batch is None:
        return {}
    if getattr(batch, "blocks", None) is not None:
        by_code = index_batch_blocks(batch)
        return {sec: block for sec, code in zip(chunk, codes, strict=True) if (block := by_code.get(code)) is not None}
    key = block_full_code(batch)
    if key is not None:
        for sec, code in zip(chunk, codes, strict=True):
            if code == key:
                return {sec: batch}
    return {}


def _fetch_historical_finance_chunk(
    client: Any,
    chunk: tuple[Security, ...],
    budget: Budget,
) -> dict[Security, FinanceShareRecord]:
    codes = [symbol(sec) for sec in chunk]
    page = budget.read(lambda codes=codes: client.corporate.finance_batch(codes, on_missing="skip"))
    records = indexed_records(page.records)
    parsed: dict[Security, FinanceShareRecord] = {}
    for sec in chunk:
        raw = records.get(sec)
        if raw is None:
            continue
        ipo_date = parse_date_value(getattr(raw, "ipo_date", None))
        total = _optional_positive_decimal(getattr(raw, "total_shares", None))
        circulating = _optional_positive_decimal(getattr(raw, "circulating_shares", None))
        parsed[sec] = (ipo_date, (total, circulating))
    return parsed


def _apply_finance_share_record(
    shares_map: dict[Security, ShareCapitalPair],
    security: Security,
    trading_date: date,
    record: FinanceShareRecord,
) -> None:
    ipo_date, (fin_total, fin_circulating) = record
    if ipo_date is not None and trading_date < ipo_date:
        return
    cur_total, cur_circulating = shares_map.get(security, (None, None))
    shares_map[security] = (
        cur_total if cur_total is not None else fin_total,
        cur_circulating if cur_circulating is not None else fin_circulating,
    )


def _read_historical_opening_matches_chunk(
    client: Any,
    chunk: tuple[Security, ...],
    trading_date: date,
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    if len(chunk) == 1:
        return {chunk[0]: budget.read(lambda code=codes[0]: client.trades.opening_match_history(code, trading_date))}
    batch = budget.read(lambda codes=codes: client.trades.opening_match_history(codes, trading_date))
    result: dict[Security, Any] = {}
    for sec, code in zip(chunk, codes, strict=True):
        result[sec] = batch.get(code) if isinstance(batch, dict) else None
    return result


def _parse_historical_opening_match(
    security: Security,
    tick: Any,
    trading_date: date,
) -> tuple[Decimal | None, int | None]:
    if tick is None:
        return None, None
    if hasattr(tick, "exchange") and hasattr(tick, "code"):
        check_identity(tick, security)
    if getattr(tick, "event_kind", None) == "auction_snapshot":
        return None, None
    if getattr(tick, "status_raw", None) == _AUCTION_SNAPSHOT_STATUS:
        return None, None
    if getattr(tick, "time_minutes", None) != _OPENING_MATCH_MINUTE:
        return None, None
    trade_dt = getattr(tick, "trade_datetime", None)
    tick_day = parse_date_value(getattr(tick, "trading_date", None))
    if trade_dt is not None:
        if not isinstance(trade_dt, datetime):
            return None, None
        local = trade_dt.astimezone(BEIJING) if trade_dt.tzinfo is not None else trade_dt
        if local.date() != trading_date or local.hour * 60 + local.minute != _OPENING_MATCH_MINUTE:
            return None, None
    elif tick_day is not None:
        if tick_day != trading_date:
            return None, None
    else:
        return None, None
    price = auction_price(security, tick)
    volume = getattr(tick, "volume", None)
    shares = volume * 100 if type(volume) is int and volume >= 0 else None
    if price is None or shares is None:
        return None, None
    return price, shares


def _read_historical_opening_unmatched(
    client: Any,
    security: Security,
    trading_date: date,
    now_bj: datetime,
    budget: Budget,
    *,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> int | None:
    if datetime.combine(trading_date, time(9, 25), BEIJING) > now_bj:
        return None
    code = symbol(security)
    try:
        series = budget.read(lambda code=code: client.auctions.series(code, date=trading_date))
        if series is None:
            return None
        check_identity(series, security)
        series_day = parse_date_value(getattr(series, "trading_date", None))
        if series_day != trading_date:
            return None
        points = getattr(series, "points", None)
        if points is None:
            return None
        max_seconds = (
            now_bj.hour * 3600 + now_bj.minute * 60 + now_bj.second + 60 if trading_date == now_bj.date() else None
        )
        final_point = select_final_morning_auction_point(points, max_time_seconds=max_seconds)
        if final_point is None:
            return None
        unmatched_lots = getattr(final_point, "unmatched_signed_raw", None)
        if type(unmatched_lots) is not int:
            return None
        return unmatched_lots * 100
    except (Rejected, *transport_errors):
        raise
    except soft_errors:
        budget.remaining()
        return None


def _log_money_flow_failure(operation: str, exc: BaseException) -> None:
    error_code = exc.problem.code if isinstance(exc, Rejected) else type(exc).__name__
    logger.warning(
        "eltdx.money_flow_failed",
        plugin_id="eltdx",
        operation=operation,
        error_code=error_code,
    )


def _fetch_money_flow_daily_chunk(
    client: Any,
    chunk: tuple[Security, ...],
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    budget.remaining()
    if len(chunk) == 1:
        return {chunk[0]: client.money_flow.daily(codes[0])}
    batch = client.money_flow.daily(codes)
    budget.remaining()
    by_full_code = index_batch_blocks(batch)
    return {sec: by_full_code.get(code) for sec, code in zip(chunk, codes, strict=True)}


def _fetch_money_flow_history_chunk(
    client: Any,
    chunk: tuple[Security, ...],
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    budget.remaining()
    if len(chunk) == 1:
        return {chunk[0]: client.money_flow.history(codes[0], days=_MONEY_FLOW_HISTORY_DAYS)}
    batch = client.money_flow.history(codes, days=_MONEY_FLOW_HISTORY_DAYS)
    budget.remaining()
    result: dict[Security, Any] = {}
    for sec, code in zip(chunk, codes, strict=True):
        result[sec] = batch.get(code) if isinstance(batch, dict) else None
    return result


def _collect_money_flow_isolated[T](
    targets: tuple[Security, ...],
    operation: str,
    fetch: Callable[[tuple[Security, ...]], dict[Security, T]],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> dict[Security, T]:
    errors = (Rejected, *transport_errors, *soft_errors)
    collected: dict[Security, T] = {}
    for offset in range(0, len(targets), _BATCH_CHUNK_SIZE):
        chunk = targets[offset : offset + _BATCH_CHUNK_SIZE]
        try:
            collected.update(fetch(chunk))
            budget.remaining()
            continue
        except errors as exc:
            budget.remaining()
            if len(chunk) == 1:
                _log_money_flow_failure(operation, exc)
                continue
        for sec in chunk:
            try:
                collected.update(fetch((sec,)))
                budget.remaining()
            except errors as exc:
                budget.remaining()
                _log_money_flow_failure(operation, exc)
    return collected


def _money_flow_from_daily(security: Security, trading_date: date, flow: Any) -> Decimal | None:
    if flow is None:
        return None
    code = symbol(security)
    full = getattr(flow, "full_code", None)
    if isinstance(full, str):
        if full.lower() != code:
            raise ValueError("资金流证券身份不匹配。")
    else:
        check_identity(flow, security)
    for row in getattr(flow, "records", ()):
        if parse_date_value(getattr(row, "date", None)) == trading_date:
            return parse_finite_decimal(getattr(row, "main_net", None))
    return None


def _money_flow_from_history(security: Security, trading_date: date, series: Any) -> Decimal | None:
    if series is None:
        return None
    accepted_codes = {symbol(security), security.code}
    series_code = getattr(series, "code", None)
    if isinstance(series_code, str) and series_code.strip().lower() not in accepted_codes:
        return None
    for row in getattr(series, "rows", ()):
        if not isinstance(row, dict):
            continue
        row_code = row.get(_MONEY_FLOW_CODE_KEY)
        if isinstance(row_code, str) and row_code.strip() and row_code.strip().lower() not in accepted_codes:
            continue
        if parse_date_value(row.get(_MONEY_FLOW_DATE_KEY)) == trading_date:
            return parse_finite_decimal(row.get(_MONEY_FLOW_MAIN_NET_KEY))
    return None


def read_historical_day_facts(
    client: Any,
    *,
    securities: tuple[Security, ...],
    trading_date: date,
    now_bj: datetime,
    load_directory_info: Callable[[Security, date, Budget], DirectoryInfo],
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
    entity_cache: HistoricalEntityCache | None = None,
) -> dict[Security, HistoricalDayFacts | Problem]:
    day = now_bj.date()
    result: dict[Security, HistoricalDayFacts | Problem] = {}
    directory_info: dict[Security, DirectoryInfo] = {}
    valid_securities: list[Security] = []
    for security in securities:
        try:
            directory_info[security] = load_directory_info(security, day, budget)
        except DirectoryInvalid as exc:
            result[security] = exc.problem
            continue
        valid_securities.append(security)

    limit_eligible = tuple(
        sec for sec in valid_securities if _historical_limit_eligible(sec, directory_info[sec], trading_date)
    )
    limits_map = (
        _read_chunked_with_soft_fallback(
            limit_eligible,
            lambda chunk: _fetch_historical_limits_chunk(client, chunk, trading_date, budget),
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
        )
        if limit_eligible
        else {}
    )

    shares_map: dict[Security, ShareCapitalPair] = {}
    finance_fallback_targets: list[Security] = []
    resolved_share_rows: dict[Security, tuple[ShareChangeRow, ...]] = {}
    share_change_missing: list[Security] = []
    for security in valid_securities:
        if not is_ordinary_stock(security):
            continue
        cached_rows = entity_cache.get_share_changes(day, security) if entity_cache is not None else None
        if cached_rows is not None:
            resolved_share_rows[security] = cached_rows
        else:
            share_change_missing.append(security)

    if share_change_missing:
        raw_share_changes = _read_chunked_with_soft_fallback(
            tuple(share_change_missing),
            lambda chunk: _fetch_share_changes_chunk(client, chunk, budget),
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
            chunk_size=_CAPITAL_CHANGE_BATCH_SIZE,
        )
        for security in share_change_missing:
            block = raw_share_changes.get(security)
            if block is None:
                shares_map[security] = (None, None)
                continue
            try:
                check_identity(block, security)
                rows = tuple(
                    sorted(
                        (
                            parsed
                            for row in block.records
                            if (parsed := _parse_share_change_row(row, security)) is not None
                        ),
                        key=lambda item: item[0],
                    )
                )
            except (Rejected, *transport_errors):
                raise
            except soft_errors:
                budget.remaining()
                shares_map[security] = (None, None)
                continue
            if entity_cache is not None:
                entity_cache.put_share_changes(day, security, rows)
            resolved_share_rows[security] = rows

    for security, rows in resolved_share_rows.items():
        share_pair, need_fallback = _share_capital_at_date(rows, trading_date)
        shares_map[security] = share_pair
        if need_fallback:
            cached_finance = entity_cache.get_finance_shares(day, security) if entity_cache is not None else None
            if cached_finance is not None:
                _apply_finance_share_record(shares_map, security, trading_date, cached_finance)
            else:
                finance_fallback_targets.append(security)

    if finance_fallback_targets:
        finance_map = _read_chunked_with_soft_fallback(
            tuple(finance_fallback_targets),
            lambda chunk: _fetch_historical_finance_chunk(client, chunk, budget),
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
        )
        for sec, record in finance_map.items():
            if entity_cache is not None:
                entity_cache.put_finance_shares(day, sec, record)
            _apply_finance_share_record(shares_map, sec, trading_date, record)

    opening_after_cutoff = datetime.combine(trading_date, time(9, 25), BEIJING) > now_bj
    auction_targets = tuple(sec for sec in valid_securities if not is_index_security(sec) and not opening_after_cutoff)
    opening_matches = (
        _read_chunked_with_soft_fallback(
            auction_targets,
            lambda chunk: _read_historical_opening_matches_chunk(client, chunk, trading_date, budget),
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
        )
        if auction_targets
        else {}
    )

    closed_money_flow_after_cutoff = datetime.combine(trading_date, time(15), BEIJING) > now_bj
    flow_age_days = (day - trading_date).days
    flow_targets: tuple[Security, ...] = ()
    daily_flow_targets: tuple[Security, ...] = ()
    if not closed_money_flow_after_cutoff and flow_age_days <= _MONEY_FLOW_HISTORY_MAX_AGE_DAYS:
        flow_targets = tuple(sec for sec in valid_securities if is_ordinary_stock(sec))
        if flow_age_days <= _MONEY_FLOW_DAILY_MAX_AGE_DAYS:
            daily_flow_targets = flow_targets

    daily_flows = _collect_money_flow_isolated(
        daily_flow_targets,
        "money_flow.daily",
        lambda chunk: _fetch_money_flow_daily_chunk(client, chunk, budget),
        budget,
        transport_errors,
        soft_errors,
    )
    resolved_flows: dict[Security, Decimal | None] = {}
    history_need_list: list[Security] = []
    for security in flow_targets:
        value: Decimal | None = None
        try:
            value = _money_flow_from_daily(security, trading_date, daily_flows.get(security))
        except (Rejected, *transport_errors):
            raise
        except soft_errors as exc:
            budget.remaining()
            _log_money_flow_failure("money_flow.daily", exc)
        if value is not None:
            resolved_flows[security] = value
        else:
            history_need_list.append(security)

    history_flows = _collect_money_flow_isolated(
        tuple(history_need_list),
        "money_flow.history",
        lambda chunk: _fetch_money_flow_history_chunk(client, chunk, budget),
        budget,
        transport_errors,
        soft_errors,
    )

    for security in valid_securities:
        upper, lower = limits_map.get(security, (None, None))
        total_shares, circulating_shares = shares_map.get(security, (None, None))
        opening_price: Decimal | None = None
        opening_shares: int | None = None
        opening_unmatched: int | None = None
        daily_flow: Decimal | None = None
        if not is_index_security(security):
            try:
                opening_price, opening_shares = _parse_historical_opening_match(
                    security, opening_matches.get(security), trading_date
                )
            except (Rejected, *transport_errors):
                raise
            except soft_errors:
                budget.remaining()
            if not opening_after_cutoff:
                opening_unmatched = _read_historical_opening_unmatched(
                    client,
                    security,
                    trading_date,
                    now_bj,
                    budget,
                    transport_errors=transport_errors,
                    soft_errors=soft_errors,
                )
            if security in resolved_flows:
                daily_flow = resolved_flows[security]
            elif security in history_flows:
                try:
                    daily_flow = _money_flow_from_history(security, trading_date, history_flows[security])
                except (Rejected, *transport_errors):
                    raise
                except soft_errors as exc:
                    budget.remaining()
                    _log_money_flow_failure("money_flow.history", exc)
        result[security] = HistoricalDayFacts(
            security,
            trading_date,
            stamp_factory(),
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
