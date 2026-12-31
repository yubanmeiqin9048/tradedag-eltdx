import math
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from threading import Event
from typing import Any

from tradedag_sdk import (
    Bar,
    CapitalChanges,
    CorporateAction,
    HistoricalDailyBar,
    HistoricalDailyBars,
    HistoricalDailyMoneyFlow,
    HistoricalDailyMoneyFlows,
    HistoricalIntraday,
    HistoricalMinuteBar,
    HistoricalOpeningAuction,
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

CENT = Decimal("0.01")
OPEN_AUCTION_START_SECONDS = 9 * 3600 + 15 * 60
OPEN_AUCTION_END_SECONDS = 9 * 3600 + 26 * 60

_BATCH_CHUNK_SIZE = 80
_CAPITAL_CHANGE_BATCH_SIZE = 75
_MONEY_FLOW_HISTORY_BATCH_SIZE = 40
_OPENING_AUCTION_MAX_WORKERS = 8
_KLINE_PAGE_SIZE = 800
_ONE_MINUTE_BARS_PER_DAY = 240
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
_MONEY_FLOW_DAILY_MAX_CALENDAR_DAYS = 5
_MONEY_FLOW_HISTORY_DAYS = 60
_MONEY_FLOW_DATE_KEY = "N001"
_MONEY_FLOW_CODE_KEY = "N002"
_MONEY_FLOW_MAIN_NET_KEY = "N004"
_MEMBER_REJECT_CODES = frozenset({"read_failed", "missing_input", "history_short", "unsupported"})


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


def _has_morning_close_on_date(bars: Any, trading_date: date) -> bool:
    for raw in bars:
        at = raw.time.astimezone(BEIJING)
        if at.date() == trading_date and at.time() == time(11, 30):
            return True
    return False


def _normalize_midday_close_alias(
    at: datetime,
    duration_minutes: int,
    *,
    now_bj: datetime | None,
    is_latest: bool,
    has_morning_close_on_day: bool,
    preceding_at: datetime | None,
) -> datetime:
    if (
        now_bj is None
        or has_morning_close_on_day
        or at.time() != time(13, 0)
        or at.date() != now_bj.date()
        or now_bj.time() < time(11, 29)
    ):
        return at
    if is_latest and now_bj.time() <= time(13, 1):
        return datetime.combine(at.date(), time(11, 30), BEIJING)
    expected_prev = (datetime.combine(at.date(), time(11, 30), BEIJING) - timedelta(minutes=duration_minutes)).time()
    if preceding_at is not None and preceding_at.date() == at.date() and preceding_at.time() == expected_prev:
        return datetime.combine(at.date(), time(11, 30), BEIJING)
    return at


def bar_interval(
    raw: Any,
    period: str,
    *,
    now_bj: datetime | None = None,
    is_latest: bool = False,
    has_morning_close_on_day: bool = False,
    preceding_at: datetime | None = None,
) -> tuple[datetime, datetime]:
    at = raw.time.astimezone(BEIJING)
    if period == "day":
        return datetime.combine(at.date(), time(9, 30), BEIJING), datetime.combine(at.date(), time(15), BEIJING)
    # TDX 0x052d 原始分钟线时刻（eltdx bar_time="start" 透传）实际为周期右端点（如 1m 09:31–11:30、13:01–15:00）。
    # 当日午休及盘后清算前，TDX 服务端会将当日上午最后一根收盘 K 线（11:30）标为 13:00。
    duration = int(period[:-1])
    at = _normalize_midday_close_alias(
        at,
        duration,
        now_bj=now_bj,
        is_latest=is_latest,
        has_morning_close_on_day=has_morning_close_on_day,
        preceding_at=preceding_at,
    )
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


def milli_price(milli: Any, fallback: Any, tick: Decimal) -> Decimal | None:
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
    open_p = milli_price(getattr(raw, "open_price_milli", None), getattr(raw, "open", None), tick)
    high_p = milli_price(getattr(raw, "high_price_milli", None), getattr(raw, "high", None), tick)
    low_p = milli_price(getattr(raw, "low_price_milli", None), getattr(raw, "low", None), tick)
    close_p = milli_price(getattr(raw, "close_price_milli", None), getattr(raw, "close", None), tick)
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


def _estimate_1m_initial_offset(now_date: date, trading_date: date) -> int:
    calendar_days = max(0, (now_date - trading_date).days)
    estimated_trading_days = max(0, int(calendar_days * 5 / 7) - 1)
    return estimated_trading_days * _ONE_MINUTE_BARS_PER_DAY


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


@dataclass
class _OneMinuteAccumulator:
    trading_date: date
    now_date: date
    next_offset: int
    bars_by_day: dict[date, dict[datetime, HistoricalMinuteBar]] = field(default_factory=dict)
    first_raw_by_day: dict[date, Any] = field(default_factory=dict)
    day_offset_bounds: dict[date, tuple[int, int]] = field(default_factory=dict)
    fetched_ranges: list[tuple[int, int]] = field(default_factory=list)
    fetched_offsets: set[int] = field(default_factory=set)
    upper_empty_offset: int | None = None
    earliest_day: date | None = None

    def _interval_days(self, lo: int, hi: int) -> list[date]:
        return sorted(
            day for day, (day_min, day_max) in self.day_offset_bounds.items() if day_min < hi and day_max >= lo
        )

    def _target_interval(self) -> tuple[tuple[int, int], list[date]] | None:
        for lo, hi in self.fetched_ranges:
            days = self._interval_days(lo, hi)
            if not days:
                continue
            if self.trading_date in days:
                return (lo, hi), days
            if days[0] < self.trading_date < days[-1]:
                return (lo, hi), days
        return None

    def is_resolved(self) -> bool:
        hit = self._target_interval()
        if hit is None:
            return False
        (lo, _hi), days = hit
        if self.trading_date in self.bars_by_day:
            has_older = days[0] < self.trading_date
            has_newer_or_head = lo == 0 or days[-1] > self.trading_date
            return has_older and has_newer_or_head
        return days[0] < self.trading_date < days[-1]

    @property
    def exhausted_window(self) -> bool:
        return (
            self.trading_date not in self.bars_by_day
            and self.earliest_day is not None
            and (self.earliest_day - self.trading_date).days > _ONE_MINUTE_WINDOW_CALENDAR_DAYS
        )

    def _previous_close_for(self, day: date, days: list[date], ident: Security) -> Decimal | None:
        older_days = [item for item in days if item < day]
        if older_days:
            prev_bars = self.bars_by_day.get(older_days[-1])
            if prev_bars:
                return prev_bars[max(prev_bars)].close
        first_raw = self.first_raw_by_day.get(day)
        if first_raw is not None:
            return milli_price(getattr(first_raw, "last_close_price_milli", None), None, price_tick(ident))
        return None

    def _build_extra_days(self, ident: Security, stamp: Stamp) -> tuple[HistoricalIntraday, ...]:
        extras: dict[date, HistoricalIntraday] = {}
        for lo, hi in self.fetched_ranges:
            days = self._interval_days(lo, hi)
            if len(days) < 3:
                continue
            for day in days[1:-1]:
                if day == self.trading_date or day >= self.now_date or day in extras:
                    continue
                day_map = self.bars_by_day.get(day)
                if not day_map:
                    continue
                ordered = tuple(day_map[start] for start in sorted(day_map))
                extras[day] = HistoricalIntraday(
                    ident,
                    day,
                    stamp,
                    "ohlc",
                    self._previous_close_for(day, days, ident),
                    ordered[0].open,
                    ordered,
                )
        return tuple(extras[day] for day in sorted(extras))

    def build(self, ident: Security, stamp_factory: Callable[[], Stamp]) -> HistoricalIntraday | None:
        if not self.is_resolved():
            return None
        hit = self._target_interval()
        assert hit is not None
        _interval, days = hit
        stamp = stamp_factory()
        extra_days = self._build_extra_days(ident, stamp)
        day_map = self.bars_by_day.get(self.trading_date)
        prev_close = self._previous_close_for(self.trading_date, days, ident)
        if day_map:
            ordered = tuple(day_map[start] for start in sorted(day_map))
            return HistoricalIntraday(
                ident,
                self.trading_date,
                stamp,
                "ohlc",
                prev_close,
                ordered[0].open,
                ordered,
                extra_days=extra_days,
            )
        return HistoricalIntraday(
            ident,
            self.trading_date,
            stamp,
            "ohlc",
            prev_close,
            None,
            (),
            extra_days=extra_days,
        )

    def choose_next_offset(self) -> int | None:
        if self.is_resolved() or self.exhausted_window:
            return None
        if not self.fetched_ranges:
            if self.upper_empty_offset is None or self.upper_empty_offset == 0:
                return None
            candidate = 0 if self.upper_empty_offset <= _KLINE_PAGE_SIZE else self.upper_empty_offset // 2
            return None if candidate in self.fetched_offsets else candidate

        if self.trading_date in self.bars_by_day:
            for idx, (lo, hi) in enumerate(self.fetched_ranges):
                days = self._interval_days(lo, hi)
                if self.trading_date not in days:
                    continue
                if days[0] >= self.trading_date:
                    if self.upper_empty_offset is not None and hi >= self.upper_empty_offset:
                        return None
                    candidate = hi
                else:
                    if lo == 0:
                        return None
                    prev_hi = self.fetched_ranges[idx - 1][1] if idx > 0 else 0
                    candidate = prev_hi if lo - prev_hi <= _KLINE_PAGE_SIZE else max(prev_hi, lo - _KLINE_PAGE_SIZE)
                return None if candidate in self.fetched_offsets else candidate

        newer_interval: tuple[int, int, date] | None = None
        older_interval: tuple[int, int, date] | None = None
        for lo, hi in self.fetched_ranges:
            days = self._interval_days(lo, hi)
            if not days:
                continue
            if days[0] > self.trading_date:
                newer_interval = (lo, hi, days[0])
            elif days[-1] < self.trading_date and older_interval is None:
                older_interval = (lo, hi, days[-1])

        if newer_interval is not None and older_interval is not None:
            gap_lo = newer_interval[1]
            gap_hi = older_interval[0]
            if gap_lo >= gap_hi:
                return None
            gap = gap_hi - gap_lo
            candidate = gap_lo if gap <= _KLINE_PAGE_SIZE else gap_lo + gap // 2
        elif newer_interval is not None:
            _lo, hi, oldest_day = newer_interval
            if self.upper_empty_offset is not None and hi >= self.upper_empty_offset:
                return None
            cal_gap = (oldest_day - self.trading_date).days
            est_gap_tdays = max(0, int(cal_gap * 5 / 7) - 1)
            candidate = hi + est_gap_tdays * _ONE_MINUTE_BARS_PER_DAY
            if self.upper_empty_offset is not None and candidate >= self.upper_empty_offset:
                gap = self.upper_empty_offset - hi
                candidate = hi if gap <= _KLINE_PAGE_SIZE else hi + gap // 2
        elif older_interval is not None:
            lo, _hi, newest_day = older_interval
            if lo == 0:
                return None
            cal_gap = (self.trading_date - newest_day).days
            est_back_bars = max(_KLINE_PAGE_SIZE, int(cal_gap * 5 / 7) * _ONE_MINUTE_BARS_PER_DAY)
            candidate = max(0, lo - est_back_bars)
        else:
            return None
        return None if candidate in self.fetched_offsets else candidate


def _accumulate_1m_page(
    acc: _OneMinuteAccumulator,
    page: Any,
    *,
    offset: int,
    ident: Security,
    now_bj: datetime,
    tick: Decimal,
    index_mode: bool,
) -> None:
    check_identity(page, ident)
    bars_raw = page.bars
    acc.fetched_offsets.add(offset)
    if not bars_raw:
        acc.upper_empty_offset = offset if acc.upper_empty_offset is None else min(acc.upper_empty_offset, offset)
        return
    total = len(bars_raw)
    has_morning_close = _has_morning_close_on_date(bars_raw, now_bj.date())
    page_seen_starts: set[datetime] = set()
    for idx, raw in enumerate(reversed(bars_raw)):
        pos = total - 1 - idx
        bar_offset = offset + idx
        preceding_at = bars_raw[pos - 1].time.astimezone(BEIJING) if pos > 0 else None
        start, end = bar_interval(
            raw,
            "1m",
            now_bj=now_bj,
            is_latest=(offset == 0 and idx == 0),
            has_morning_close_on_day=has_morning_close,
            preceding_at=preceding_at,
        )
        if start in page_seen_starts:
            raise Rejected(Problem("read_failed", "1 分钟 K 线时间重复。", subject=ident))
        page_seen_starts.add(start)
        bar_day = start.date()
        if acc.earliest_day is None or bar_day < acc.earliest_day:
            acc.earliest_day = bar_day
        day_map = acc.bars_by_day.setdefault(bar_day, {})
        if start in day_map:
            if not any(lo <= bar_offset < hi for lo, hi in acc.fetched_ranges):
                raise Rejected(Problem("read_failed", "1 分钟 K 线时间重复。", subject=ident))
        else:
            day_map[start] = _historical_minute_bar(raw, start, end, tick, index_mode=index_mode)
            if bar_day not in acc.first_raw_by_day or start == min(day_map):
                acc.first_raw_by_day[bar_day] = raw
        bounds = acc.day_offset_bounds.get(bar_day)
        if bounds is None:
            acc.day_offset_bounds[bar_day] = (bar_offset, bar_offset)
        else:
            acc.day_offset_bounds[bar_day] = (min(bounds[0], bar_offset), max(bounds[1], bar_offset))
    acc.fetched_ranges = _merge_intervals([*acc.fetched_ranges, (offset, offset + total)])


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
    raw = budget.call(
        lambda client: client.bars.get(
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
    chunk: tuple[Security, ...],
    *,
    offset: int,
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    target: str | list[str] = codes[0] if len(chunk) == 1 else codes
    raw = budget.call(
        lambda client: client.delisted_bars.get(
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
    chunk: tuple[Security, ...],
    *,
    offset: int,
    trading_date: date,
    use_minutes: bool,
    budget: Budget,
) -> dict[Security, Any]:
    if not use_minutes:
        return _fetch_bars_chunk(
            chunk,
            period="1m",
            adjust="none",
            offset=offset,
            count=_KLINE_PAGE_SIZE,
            budget=budget,
        )
    codes = [f"{sec.market.lower()}{sec.code}" for sec in chunk]
    target: str | list[str] = codes[0] if len(chunk) == 1 else codes
    raw = budget.call(lambda client: client.minutes.history(target, trading_date))
    if len(chunk) == 1:
        return {chunk[0]: raw} if raw is not None else {}
    return _batch_pages_map(raw, chunk)


def _read_intraday_1m_batches(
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
    initial_offset = _estimate_1m_initial_offset(now_bj.date(), trading_date)
    accs: dict[Security, _OneMinuteAccumulator] = {
        sec: _OneMinuteAccumulator(trading_date=trading_date, now_date=now_bj.date(), next_offset=initial_offset)
        for sec in securities
    }
    minutes_only: set[Security] = set()
    pending = list(securities)
    for _ in range(_ONE_MINUTE_MAX_PAGES):
        if not pending:
            break
        grouped: dict[int, list[Security]] = {}
        for sec in pending:
            grouped.setdefault(accs[sec].next_offset, []).append(sec)
        pages: dict[Security, Any] = {}
        for offset, group in grouped.items():
            pages.update(
                _read_chunked_with_soft_fallback(
                    tuple(group),
                    lambda chunk, offset=offset: _fetch_intraday_chunk_pages(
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
            acc = accs[sec]
            try:
                page = pages.get(sec)
                if page is None:
                    minutes_only.add(sec)
                    continue
                _accumulate_1m_page(
                    acc,
                    page,
                    offset=acc.next_offset,
                    ident=sec,
                    now_bj=now_bj,
                    tick=price_tick(sec),
                    index_mode=is_index_security(sec),
                )
                built = acc.build(sec, stamp_factory)
                if built is not None:
                    resolved[sec] = built
                    continue
                next_offset = acc.choose_next_offset()
                if next_offset is None:
                    minutes_only.add(sec)
                    continue
                acc.next_offset = next_offset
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
        price = milli_price(getattr(point, "price_milli", None), getattr(point, "price", None), tick)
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
            securities,
            trading_date=trading_date,
            stamp_factory=stamp_factory,
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
        )
    else:
        resolved, failed, fallback = _read_intraday_1m_batches(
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
    tick: Decimal,
    index_mode: bool,
    duplicate_message: str,
) -> bool:
    reached_before_start = False
    for raw in reversed(page.bars):
        day = _bar_date(raw)
        if day < start_date:
            reached_before_start = True
        if day in collected:
            raise Rejected(Problem("read_failed", duplicate_message, subject=security))
        collected[day] = _historical_daily_bar(raw, day, tick, index_mode=index_mode)
    return reached_before_start


def _build_daily_bars_result(
    security: Security,
    start_date: date,
    end_date: date,
    stamp_factory: Callable[[], Stamp],
    collected: dict[date, HistoricalDailyBar],
    *,
    delisted: bool,
    exhausted_start: bool,
) -> HistoricalDailyBars:
    ordered = tuple(collected[day] for day in sorted(collected))
    actual_start = min(start_date, ordered[0].trading_date) if ordered else start_date
    actual_end = max(end_date, ordered[-1].trading_date) if ordered else end_date
    return HistoricalDailyBars(
        security,
        actual_start,
        actual_end,
        stamp_factory(),
        ordered,
        delisted=delisted,
        exhausted_start=exhausted_start,
    )


def _read_delisted_daily_bars_batch(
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
                    lambda chunk, offset=offset: _fetch_delisted_bars_chunk(chunk, offset=offset, budget=budget),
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
                    result[sec] = _build_daily_bars_result(
                        sec, start_date, end_date, stamp_factory, {}, delisted=False, exhausted_start=False
                    )
                else:
                    result[sec] = Problem("read_failed", "退市历史日线读取失败。", subject=sec)
                continue
            try:
                check_identity(page, sec)
                if not page.bars:
                    result[sec] = _build_daily_bars_result(
                        sec,
                        start_date,
                        end_date,
                        stamp_factory,
                        collected[sec],
                        delisted=delisted[sec],
                        exhausted_start=True,
                    )
                    continue
                delisted[sec] = True
                reached_before_start = _consume_daily_bars_page(
                    page,
                    collected[sec],
                    security=sec,
                    start_date=start_date,
                    tick=price_tick(sec),
                    index_mode=False,
                    duplicate_message="退市历史日线日期重复。",
                )
                if reached_before_start:
                    result[sec] = _build_daily_bars_result(
                        sec,
                        start_date,
                        end_date,
                        stamp_factory,
                        collected[sec],
                        delisted=True,
                        exhausted_start=False,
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
    批量分页无损读取不复权历史日线并保留已拉取分页内的全部有效日线；无在市日线的普通 A 股批量回退退市历史日线。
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
                        result[sec] = _build_daily_bars_result(
                            sec,
                            start_date,
                            end_date,
                            stamp_factory,
                            collected[sec],
                            delisted=False,
                            exhausted_start=True,
                        )
                    continue
                total_fetched[sec] += len(page.bars)
                reached_before_start = _consume_daily_bars_page(
                    page,
                    collected[sec],
                    security=sec,
                    start_date=start_date,
                    tick=price_tick(sec),
                    index_mode=is_index_security(sec),
                    duplicate_message="历史日线日期重复。",
                )
                if reached_before_start:
                    result[sec] = _build_daily_bars_result(
                        sec,
                        start_date,
                        end_date,
                        stamp_factory,
                        collected[sec],
                        delisted=False,
                        exhausted_start=False,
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
                total = len(page.bars)
                has_morning_close = _has_morning_close_on_date(page.bars, page_now_bj.date())
                for idx, raw in enumerate(reversed(page.bars)):
                    pos = total - 1 - idx
                    preceding_at = page.bars[pos - 1].time.astimezone(BEIJING) if pos > 0 else None
                    start, end = bar_interval(
                        raw,
                        spec.period,
                        now_bj=page_now_bj,
                        is_latest=(offset == 0 and idx == 0),
                        has_morning_close_on_day=has_morning_close,
                        preceding_at=preceding_at,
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
            lambda chunk: _fetch_share_changes_chunk(chunk, budget),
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
        page = budget.call(
            lambda client, start=offset: client.trades.history_batch(
                code, trading_date, start=start, count=_TRADE_PAGE_SIZE
            )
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


def _fetch_share_changes_chunk(
    chunk: tuple[Security, ...],
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    if len(chunk) == 1:
        raw = budget.call(lambda client, code=codes[0]: client.corporate.capital_changes(code))
        return {chunk[0]: raw} if raw is not None else {}
    batch = budget.call(lambda client, codes=codes: client.corporate.capital_changes(codes))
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


def _fetch_money_flow_daily_chunk(
    chunk: tuple[Security, ...],
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    if len(chunk) == 1:
        raw = budget.call(lambda client, code=codes[0]: client.money_flow.daily(code))
        return {chunk[0]: raw} if raw is not None else {}
    batch = budget.call(lambda client, codes=codes: client.money_flow.daily(codes))
    by_full_code = index_batch_blocks(batch)
    return {sec: block for sec, code in zip(chunk, codes, strict=True) if (block := by_full_code.get(code)) is not None}


def _fetch_money_flow_history_chunk(
    chunk: tuple[Security, ...],
    budget: Budget,
) -> dict[Security, Any]:
    codes = [symbol(sec) for sec in chunk]
    if len(chunk) == 1:
        raw = budget.call(lambda client, code=codes[0]: client.money_flow.history(code, days=_MONEY_FLOW_HISTORY_DAYS))
        return {chunk[0]: raw} if raw is not None else {}
    batch = budget.call(lambda client, codes=codes: client.money_flow.history(codes, days=_MONEY_FLOW_HISTORY_DAYS))
    if not isinstance(batch, dict):
        return {}
    return {sec: series for sec, code in zip(chunk, codes, strict=True) if (series := batch.get(code)) is not None}


def _parse_money_flow_daily_block(security: Security, flow: Any) -> dict[date, Decimal]:
    code = symbol(security)
    full = getattr(flow, "full_code", None)
    if isinstance(full, str):
        if full.lower() != code:
            raise ValueError("资金流证券身份不匹配。")
    else:
        check_identity(flow, security)
    parsed: dict[date, Decimal] = {}
    for row in getattr(flow, "records", ()):
        day = parse_date_value(getattr(row, "date", None))
        value = parse_finite_decimal(getattr(row, "main_net", None))
        if day is not None and value is not None:
            parsed[day] = value
    return parsed


def _parse_money_flow_history_series(security: Security, series: Any) -> dict[date, Decimal]:
    accepted_codes = {symbol(security), security.code}
    series_code = getattr(series, "code", None)
    if isinstance(series_code, str) and series_code.strip().lower() not in accepted_codes:
        raise ValueError("历史资金流证券身份不匹配。")
    rows = getattr(series, "rows", None)
    if rows is None:
        raise ValueError("历史资金流缺少行记录。")
    parsed: dict[date, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_code = row.get(_MONEY_FLOW_CODE_KEY)
        if isinstance(row_code, str) and row_code.strip() and row_code.strip().lower() not in accepted_codes:
            continue
        day = parse_date_value(row.get(_MONEY_FLOW_DATE_KEY))
        value = parse_finite_decimal(row.get(_MONEY_FLOW_MAIN_NET_KEY))
        if day is not None and value is not None:
            parsed[day] = value
    return parsed


def _build_money_flows_result(
    security: Security,
    start_date: date,
    end_date: date,
    stamp_factory: Callable[[], Stamp],
    by_day: dict[date, Decimal],
    *,
    exhausted_start: bool,
) -> HistoricalDailyMoneyFlows:
    ordered = tuple(HistoricalDailyMoneyFlow(day, by_day[day]) for day in sorted(by_day))
    actual_start = min(start_date, ordered[0].trading_date) if ordered else start_date
    actual_end = max(end_date, ordered[-1].trading_date) if ordered else end_date
    return HistoricalDailyMoneyFlows(
        security,
        actual_start,
        actual_end,
        stamp_factory(),
        ordered,
        exhausted_start=exhausted_start,
    )


def read_daily_money_flows(
    *,
    securities: tuple[Security, ...],
    start_date: date,
    end_date: date,
    now_bj: datetime,
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> dict[Security, HistoricalDailyMoneyFlows | Problem]:
    """
    批量无损读取日度主力资金净流入；非普通 A 股直接返回空序列且 `exhausted_start=True`，
    近 5 个自然日内优先走 7709 `money_flow.daily`，未覆盖至 `start_date` 或更早日期走 7615 `money_flow.history(days=60)`。
    """
    result: dict[Security, HistoricalDailyMoneyFlows | Problem] = {}
    targets: list[Security] = []
    for sec in securities:
        if is_ordinary_stock(sec):
            targets.append(sec)
        else:
            result[sec] = HistoricalDailyMoneyFlows(
                sec, start_date, end_date, stamp_factory(), (), exhausted_start=True
            )
    if not targets:
        return result

    daily_parsed: dict[Security, dict[date, Decimal]] = {}
    history_targets: list[Security] = []
    if (now_bj.date() - start_date).days <= _MONEY_FLOW_DAILY_MAX_CALENDAR_DAYS:
        daily_raw = _read_chunked_with_soft_fallback(
            tuple(targets),
            lambda chunk: _fetch_money_flow_daily_chunk(chunk, budget),
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
            chunk_size=_BATCH_CHUNK_SIZE,
        )
        for sec in targets:
            budget.remaining()
            block = daily_raw.get(sec)
            if block is None:
                history_targets.append(sec)
                continue
            try:
                rows = _parse_money_flow_daily_block(sec, block)
            except (Rejected, *transport_errors):
                raise
            except soft_errors:
                history_targets.append(sec)
                continue
            daily_parsed[sec] = rows
            if rows and min(rows) <= start_date:
                result[sec] = _build_money_flows_result(
                    sec, start_date, end_date, stamp_factory, rows, exhausted_start=False
                )
            else:
                history_targets.append(sec)
    else:
        history_targets = list(targets)

    if history_targets:
        history_raw = _read_chunked_with_soft_fallback(
            tuple(history_targets),
            lambda chunk: _fetch_money_flow_history_chunk(chunk, budget),
            budget=budget,
            transport_errors=transport_errors,
            soft_errors=soft_errors,
            chunk_size=_MONEY_FLOW_HISTORY_BATCH_SIZE,
        )
        for sec in history_targets:
            budget.remaining()
            series = history_raw.get(sec)
            if series is None:
                result[sec] = Problem("read_failed", "历史资金流响应为空。", subject=sec)
                continue
            try:
                merged = _parse_money_flow_history_series(sec, series)
            except Rejected as exc:
                if exc.problem.code not in _MEMBER_REJECT_CODES:
                    raise
                result[sec] = replace(exc.problem, subject=exc.problem.subject or sec)
                continue
            except transport_errors:
                raise
            except soft_errors:
                result[sec] = Problem("read_failed", "历史资金流解析失败。", subject=sec)
                continue
            if sec in daily_parsed:
                merged.update(daily_parsed[sec])
            exhausted_start = (not merged) or (min(merged) >= start_date)
            result[sec] = _build_money_flows_result(
                sec, start_date, end_date, stamp_factory, merged, exhausted_start=exhausted_start
            )
    return {sec: result[sec] for sec in securities}


def _parse_opening_auction_series(
    security: Security,
    series: Any,
    *,
    trading_date: date,
    now_bj: datetime,
    stamp_factory: Callable[[], Stamp],
) -> HistoricalOpeningAuction:
    if series is None:
        raise ValueError("开盘集合竞价响应为空。")
    check_identity(series, security)
    points = getattr(series, "points", None)
    if points is None:
        raise ValueError("开盘集合竞价明细缺少点位序列。")
    series_day = parse_date_value(getattr(series, "trading_date", None))
    if series_day is not None and series_day != trading_date:
        raise ValueError("开盘集合竞价返回交易日与请求日期不符。")
    if series_day is None and points:
        raise ValueError("开盘集合竞价缺少交易日。")
    max_seconds = (
        now_bj.hour * 3600 + now_bj.minute * 60 + now_bj.second + 60 if trading_date == now_bj.date() else None
    )
    final_point = select_final_morning_auction_point(points, max_time_seconds=max_seconds)
    if final_point is None:
        return HistoricalOpeningAuction(security, trading_date, stamp_factory())
    tick = price_tick(security)
    price = milli_price(getattr(final_point, "price_milli", None), getattr(final_point, "price", None), tick)
    matched_lots = getattr(final_point, "matched_volume", None)
    if matched_lots is not None and (type(matched_lots) is not int or matched_lots < 0):
        raise ValueError("开盘集合竞价匹配量格式无效。")
    matched_shares = matched_lots * 100 if type(matched_lots) is int else None
    unmatched_lots = getattr(final_point, "unmatched_signed_raw", None)
    if unmatched_lots is not None and type(unmatched_lots) is not int:
        raise ValueError("开盘集合竞价未匹配量格式无效。")
    unmatched_shares = unmatched_lots * 100 if type(unmatched_lots) is int else None
    unmatched_amount: Decimal | None = None
    if unmatched_shares is not None:
        if unmatched_shares == 0:
            unmatched_amount = Decimal(0)
        elif price is not None and price > 0:
            unmatched_amount = price * Decimal(unmatched_shares)
    return HistoricalOpeningAuction(
        security,
        trading_date,
        stamp_factory(),
        price=price,
        matched_shares=matched_shares,
        unmatched_shares=unmatched_shares,
        unmatched_amount=unmatched_amount,
    )


def read_opening_auctions(
    *,
    securities: tuple[Security, ...],
    trading_date: date,
    now_bj: datetime,
    stamp_factory: Callable[[], Stamp],
    budget: Budget,
    transport_errors: tuple[type[BaseException], ...],
    soft_errors: tuple[type[BaseException], ...],
) -> dict[Security, HistoricalOpeningAuction | Problem]:
    """
    通过 `auctions.series`（`0x056a`）并发读取指定历史交易日 09:25 开盘集合竞价价量及未匹配数据；
    参考指数及 09:25 前直接返回合法空记录，单只软失败以 `Problem` 隔离，传输或超时故障整体抛 Rejected。
    """
    result: dict[Security, HistoricalOpeningAuction | Problem] = {}
    before_open = datetime.combine(trading_date, time(9, 25), BEIJING) > now_bj
    targets: list[Security] = []
    for sec in securities:
        if is_index_security(sec) or before_open:
            result[sec] = HistoricalOpeningAuction(sec, trading_date, stamp_factory())
        else:
            targets.append(sec)
    if not targets:
        return result

    abort = Event()

    def fetch_one(sec: Security) -> HistoricalOpeningAuction | Problem:
        if abort.is_set():
            budget.remaining()
            raise Rejected(Problem("read_failed", "上游数据读取失败。"))
        code = symbol(sec)
        try:
            series = budget.call(lambda client, code=code: client.auctions.series(code, date=trading_date))
            return _parse_opening_auction_series(
                sec,
                series,
                trading_date=trading_date,
                now_bj=now_bj,
                stamp_factory=stamp_factory,
            )
        except Rejected:
            abort.set()
            raise
        except transport_errors:
            abort.set()
            raise
        except soft_errors:
            budget.remaining()
            return Problem("read_failed", "开盘集合竞价读取失败。", subject=sec)

    if len(targets) == 1:
        result[targets[0]] = fetch_one(targets[0])
        return {sec: result[sec] for sec in securities}

    workers = min(_OPENING_AUCTION_MAX_WORKERS, len(targets))
    wrapped = logger.wrap(fetch_one)
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="eltdx-auction")
    futures: dict[Security, Future[HistoricalOpeningAuction | Problem]] = {}
    try:
        for sec in targets:
            budget.remaining()
            futures[sec] = executor.submit(wrapped, sec)
        for sec, future in futures.items():
            result[sec] = future.result()
    except BaseException:
        abort.set()
        for future in futures.values():
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
    return {sec: result[sec] for sec in securities}
