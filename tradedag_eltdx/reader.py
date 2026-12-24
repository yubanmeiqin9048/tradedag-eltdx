import re
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.plugin_api import (
    Bar,
    BookLevel,
    Clock,
    History,
    InputSpec,
    LimitEvent,
    LimitEvents,
    MarketBreadth,
    MarketBreadthHistory,
    Problem,
    Quote,
    Rejected,
    Security,
    SecurityFacts,
    Stamp,
)
from app.plugin_api.market import AuctionResult, AuctionSession, DragonBoard, MarketCapability, StopSignal

from .transport import Budget, EltdxErrorTypes, RequestSlot
from .values import BEIJING, check_identity, is_index, make_stamp, market_symbol, number, symbol

type Prices = tuple[Decimal | None, Decimal | None]

_FINANCE_FIELDS = {"circulating_shares", "total_shares", "listing_date"}
_LIMIT_FIELDS = {"upper_limit", "lower_limit"}
_BREADTH_CODES = ("sh880005", "sh880001", "sh880006")
_BREADTH_CORE_FIELDS = (
    "up_count",
    "down_count",
    "flat_count",
    "limit_up_count",
    "limit_down_count",
    "total_amount",
)
_BREADTH_LADDER_FIELDS = ("broken_limit_count", "highest_board")
_BREADTH_SEAL_RATE_DEPS = frozenset({"limit_up_count", "broken_limit_count"})
_ADJUST = {"none": "none", "forward": "qfq", "backward": "hfq"}
_CENT = Decimal("0.01")
_STAR_MARKET_CODE_PREFIX = "688"
_CHINEXT_CODE_PREFIXES = ("300", "301")
_CHINEXT_LIMIT_REFORM_DATE = date(2020, 8, 24)
_RISK_WARNING_LIMIT_REFORM_DATE = date(2026, 7, 6)
_RISK_WARNING_NAME_PREFIXES = ("ST", "*ST")
_UNPRICED_NAME_PREFIXES = ("N", "C", "S")


def _indexed(records: Any) -> dict[Security, Any]:
    return {Security(raw.exchange.upper(), raw.code): raw for raw in records}


def _missing(security: Security) -> Problem:
    return Problem("missing_input", "来源未返回该证券的数据。", subject=security)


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


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, ROUND_HALF_UP)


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


def _derived(previous: Decimal | None, ratio: int | None) -> Prices:
    if ratio is None or previous is None or not previous.is_finite() or previous <= 0:
        return None, None
    upper = max(previous + _CENT, _cents(previous * (100 + ratio) / 100))
    lower = max(_CENT, min(previous - _CENT, _cents(previous * (100 - ratio) / 100)))
    return upper, lower


def _reference(previous: Decimal, changes: list[Any]) -> Decimal | None:
    """
    每十股派息、配股价、送转及配股按上游顺序调整。
    """
    for row in changes:
        values = [number(getattr(row, key, None)) for key in ("c1_value", "c2_value", "c3_value", "c4_value")]
        if any(v is None or not v.is_finite() or v < 0 for v in values):
            return None
        cash, price, bonus, rights = (v for v in values if v is not None)
        previous = (previous * 10 - cash + price * rights) / (10 + bonus + rights)
    return _cents(previous)


def _valid_bar(bar: Bar) -> bool:
    prices = (bar.open, bar.high, bar.low, bar.close)
    if any(p is None or not p.is_finite() or p <= 0 or p != _cents(p) for p in prices):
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


_SLASH_DATE_PATTERN = re.compile(r"^(\d{4})/(\d{2})/(\d{2})(?:([ T].*))?$")


def _date_value(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.astimezone(BEIJING).date() if value.tzinfo is not None else value.date()
    if isinstance(value, date):
        return value
    if value is None or type(value) is bool:
        return None
    text = str(value).strip()
    if not text:
        return None
    if slash := _SLASH_DATE_PATTERN.fullmatch(text):
        text = f"{slash[1]}-{slash[2]}-{slash[3]}{slash[4] or ''}"
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.astimezone(BEIJING).date() if parsed.tzinfo is not None else parsed.date()


@dataclass(frozen=True, slots=True)
class _BreadthCore:
    up_count: int | None = None
    down_count: int | None = None
    flat_count: int | None = None
    limit_up_count: int | None = None
    limit_down_count: int | None = None
    total_amount: Decimal | None = None


@dataclass(frozen=True, slots=True)
class _LadderStats:
    broken_limit_count: int | None = None
    highest_board: int | None = None
    problems: tuple[Problem, ...] = ()


def _non_negative_decimal(value: Any, label: str) -> Decimal | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if type(value) is bool:
        raise ValueError(f"{label}无效。")
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f"{label}无效。") from None
    if not parsed.is_finite() or parsed < 0:
        raise ValueError(f"{label}无效。")
    return parsed


def _non_negative_int(value: Any, label: str = "家数字段") -> int | None:
    parsed = _non_negative_decimal(value, label)
    if parsed is None:
        return None
    if parsed != parsed.to_integral_value():
        raise ValueError(f"{label}无效。")
    return int(parsed)


def _index_count(value: Any) -> int | None:
    price = _non_negative_decimal(value, "统计指数家数")
    return None if price is None else round(price)


def _ladder_problems(message: str) -> tuple[Problem, ...]:
    return tuple(Problem("missing_input", message, field=field_name) for field_name in _BREADTH_LADDER_FIELDS)


def _parse_breadth_core(
    *,
    up_count: Any,
    down_count: Any,
    flat_count: Any,
    limit_up_count: Any,
    limit_down_count: Any,
    total_amount: Any,
    missing_message: str,
) -> tuple[_BreadthCore, list[Problem]]:
    core = _BreadthCore(
        up_count=_non_negative_int(up_count),
        down_count=_non_negative_int(down_count),
        flat_count=_non_negative_int(flat_count),
        limit_up_count=_non_negative_int(limit_up_count),
        limit_down_count=_non_negative_int(limit_down_count),
        total_amount=_non_negative_decimal(total_amount, "成交额字段"),
    )
    issues = [
        Problem("missing_input", missing_message, field=field_name)
        for field_name in _BREADTH_CORE_FIELDS
        if getattr(core, field_name) is None
    ]
    return core, issues


def _breadth_ratio(
    numerator: int | None,
    denominator: int | None,
    field: str,
    label: str,
    *,
    has_failed_dep: bool,
) -> tuple[Decimal | None, Problem | None]:
    if has_failed_dep:
        return None, Problem("read_failed", f"{label}依赖字段读取失败。", field=field)
    if numerator is None or denominator is None:
        return None, Problem("missing_input", f"{label}依赖字段缺失，无法计算。", field=field)
    if denominator <= 0:
        return None, Problem("missing_input", f"{label}分母为零，无法计算。", field=field)
    return Decimal(numerator) / Decimal(denominator), None


def _ladder_stats_by_day(rows: tuple[Any, ...] | list[Any], target_days: set[date]) -> dict[date, _LadderStats]:
    grouped: dict[date, list[Any]] = {}
    for row in rows:
        raw_day = getattr(row, "trading_date_value", None)
        row_day = _date_value(raw_day) or _date_value(getattr(row, "trading_date", None))
        if row_day is None or row_day not in target_days:
            continue
        grouped.setdefault(row_day, []).append(row)
    result: dict[date, _LadderStats] = {}
    for row_day, day_rows in grouped.items():
        issues: list[Problem] = []
        broken_count: int | None = 0
        highest_levels: list[int] = []
        board_levels: list[int] = []
        highest_invalid = False
        board_invalid = False
        for row in day_rows:
            status = getattr(row, "status", None)
            if status == "broken":
                if broken_count is not None:
                    broken_count += 1
            elif status not in {"limit_up", "limit_down"}:
                broken_count = None
            try:
                highest = _non_negative_int(getattr(row, "highest_board_level", None))
            except ValueError:
                highest_invalid = True
            else:
                if highest is not None:
                    highest_levels.append(highest)
            if status == "limit_up":
                try:
                    board = _non_negative_int(getattr(row, "board_level", None))
                except ValueError:
                    board_invalid = True
                else:
                    if board is not None:
                        board_levels.append(board)
        if broken_count is None:
            issues.append(
                Problem("missing_input", "涨跌停明细存在未识别状态，无法核实炸板家数。", field="broken_limit_count")
            )
        if highest_invalid:
            highest_board: int | None = None
            issues.append(
                Problem("missing_input", "涨跌停明细连板字段无效，无法核实最高连板数。", field="highest_board")
            )
        elif highest_levels:
            highest_board = max(highest_levels)
        elif board_invalid:
            highest_board = None
            issues.append(
                Problem("missing_input", "涨跌停明细连板字段无效，无法核实最高连板数。", field="highest_board")
            )
        elif board_levels and len(board_levels) == sum(
            1 for row in day_rows if getattr(row, "status", None) == "limit_up"
        ):
            highest_board = max(board_levels)
        else:
            highest_board = None
            issues.append(Problem("missing_input", "涨跌停明细缺少最高连板数。", field="highest_board"))
        result[row_day] = _LadderStats(broken_count, highest_board, tuple(issues))
    return result


def _build_market_breadth(
    trading_date: date,
    stamp: Stamp,
    core: _BreadthCore,
    ladder: _LadderStats,
    issues: list[Problem],
) -> MarketBreadth:
    failed_fields = {issue.field for issue in issues if issue.code == "read_failed"}
    up_denom = (
        core.up_count + core.down_count + core.flat_count
        if core.up_count is not None and core.down_count is not None and core.flat_count is not None
        else None
    )
    up_ratio, up_issue = _breadth_ratio(
        core.up_count,
        up_denom,
        "up_ratio",
        "上涨占比",
        has_failed_dep=False,
    )
    if up_issue is not None:
        issues.append(up_issue)
    seal_denom = (
        core.limit_up_count + ladder.broken_limit_count
        if core.limit_up_count is not None and ladder.broken_limit_count is not None
        else None
    )
    seal_rate, seal_issue = _breadth_ratio(
        core.limit_up_count,
        seal_denom,
        "seal_rate",
        "封板率",
        has_failed_dep=bool(failed_fields & _BREADTH_SEAL_RATE_DEPS),
    )
    if seal_issue is not None:
        issues.append(seal_issue)
    return MarketBreadth(
        trading_date=trading_date,
        stamp=stamp,
        up_count=core.up_count,
        down_count=core.down_count,
        flat_count=core.flat_count,
        up_ratio=up_ratio,
        limit_up_count=core.limit_up_count,
        limit_down_count=core.limit_down_count,
        broken_limit_count=ladder.broken_limit_count,
        seal_rate=seal_rate,
        highest_board=ladder.highest_board,
        total_amount=core.total_amount,
        problems=tuple(issues),
    )


def _is_suspended(bits: int | None) -> bool | None:
    """
    按 `0x053e` 交易状态字低六位判定停牌；深市非连续竞价间歇期低六位为 `0x34`–`0x36`（含 `0x20` 位），不能误判为停牌。
    """
    if bits is None:
        return None
    return (bits & 0x3F) == 0x20


class EltdxMarketCapability(MarketCapability):
    def __init__(
        self,
        clock: Clock,
        *,
        client: Any,
        slot: RequestSlot,
        source: str = "eltdx",
        errors: EltdxErrorTypes | None = None,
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
        self._slot = slot
        self._directory: OrderedDict[tuple[str, date], dict[str, list[Any]]] = OrderedDict()

    def _stamp(self, source_time: datetime | None = None) -> Stamp:
        return make_stamp(self.clock, source_time, source=self._source)

    def dragon_board(
        self, day: date, as_of: datetime, deadline: datetime, *, stop: StopSignal | None = None
    ) -> DragonBoard:
        """
        按指定日期读取沪深龙虎榜；只有两市都有有效记录时才接受整张名单。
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
                if market == 2 or code.startswith(("11", "12")):
                    continue
                if market == 1 and code.startswith(("60", "68")):
                    members.add(Security("SH", code))
                elif market == 0 and code.startswith(("00", "30")):
                    members.add(Security("SZ", code))
                else:
                    raise Rejected(Problem("read_failed", "龙虎榜证券与市场不匹配。"))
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
                event_day = _date_value(row.trading_date) or _date_value(row.trading_date_value)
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
        按已收盘交易日逐股补齐封板状态。使用连续的不复权日线、上市日和权益记录，保留实际推算依据。
        """
        from app.plugin_api.market import LimitBasis

        code = symbol(security)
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
            name, ordinary = self._security_info(security, self.clock.now().astimezone(BEIJING).date(), budget)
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
                if not _valid_bar(before) or not _valid_bar(current):
                    continue
                daily_actions = actions.get(day, [])
                reference = _reference(before.close, daily_actions)
                upper, lower = _derived(reference, ratio)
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

    def market_breadth(self, deadline: datetime, *, stop: StopSignal | None = None) -> MarketBreadth:
        """
        读取当日全市场广度实时截面；比例字段采用 0..1 口径，total_amount 单位为元，
        统计指数须完整且身份唯一，明细尚未就绪时保留已核实字段并记录字段级 Problem，不补零。

        :raises Rejected: 统计或明细读取失败、回包无效、超时（含 F10 封装的超时）或协作停止时抛出。
        """

        def collect(budget: Budget) -> MarketBreadth:
            quotes = budget.read(lambda: self._client.quotes.legacy(list(_BREADTH_CODES)))
            budget.remaining()
            by_code = {f"{quote.exchange.lower()}{quote.code}": quote for quote in quotes}
            if len(quotes) != len(_BREADTH_CODES) or by_code.keys() != set(_BREADTH_CODES):
                raise Rejected(Problem("read_failed", "全市场统计指数缺失、重复或身份不符。"))
            counts = by_code["sh880005"]
            limits = by_code["sh880006"]
            day = self.clock.now().astimezone(BEIJING).date()
            core, issues = _parse_breadth_core(
                up_count=_index_count(counts.last_price),
                down_count=_index_count(counts.open_price),
                flat_count=_index_count(counts.low_price),
                limit_up_count=_index_count(limits.last_price),
                limit_down_count=_index_count(limits.open_price),
                total_amount=counts.amount,
                missing_message="全市场统计缺少该字段。",
            )
            day_key = day.strftime("%Y%m%d")
            try:
                ladder_resp = budget.read(lambda: self._client.f10.limit_up_down_list(day_key, day_key))
                if not ladder_resp.ok:
                    raise Rejected(Problem("read_failed", "涨跌停明细读取失败。"))
                rows = ladder_resp.rows
                if not isinstance(rows, (tuple, list)):
                    raise Rejected(Problem("read_failed", "涨跌停明细格式无效。"))
                ladder = _ladder_stats_by_day(rows, {day}).get(day) or _LadderStats(
                    problems=_ladder_problems("当日涨跌停明细尚未就绪。")
                )
            except Rejected:
                raise
            except self._soft_errors:
                raise Rejected(Problem("read_failed", "涨跌停明细读取失败。")) from None
            issues.extend(ladder.problems)
            evidence = replace(self._stamp(), trading_date=day)
            return _build_market_breadth(day, evidence, core, ladder, issues)

        return self._slot.run(deadline, collect, stop=stop)

    def market_breadth_history(
        self,
        days: tuple[date, ...],
        as_of: datetime,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> MarketBreadthHistory:
        """
        对 days 去重后按交易日升序读取已收盘（含北京 15:00 当刻，不晚于 as_of 与当前时刻）的全市场广度日线；
        比例字段采用 0..1 口径，total_amount 单位为元，缺席日期不补零，单日部分字段缺失保留字段级 Problem。

        :raises Rejected: 上游读取失败、回包无效、重复交易日、窗口无有效记录、超时或协作停止时抛出。
        """
        cutoff = min(as_of, self.clock.now()).astimezone(BEIJING)
        selected = tuple(sorted(day for day in set(days) if datetime.combine(day, time(15), BEIJING) <= cutoff))
        if not selected:
            return self._slot.run(deadline, lambda _budget: MarketBreadthHistory(self._stamp(), ()), stop=stop)
        selected_set = set(selected)
        start_key = selected[0].strftime("%Y%m%d")
        end_key = selected[-1].strftime("%Y%m%d")

        def collect(budget: Budget) -> MarketBreadthHistory:
            response = budget.read(
                lambda: self._client.f10.limit_up_down_list(start_key, end_key, include_summary=True)
            )
            if not response.ok:
                raise Rejected(Problem("read_failed", "市场广度历史读取失败。"))
            overview = response.market_overview
            rows = response.rows
            if not isinstance(overview, (tuple, list)) or not isinstance(rows, (tuple, list)):
                raise Rejected(Problem("read_failed", "市场广度历史回包无效。"))
            evidence = self._stamp()
            overview_by_day: dict[date, dict[str, Any]] = {}
            for item in overview:
                if not isinstance(item, dict):
                    raise Rejected(Problem("read_failed", "市场广度历史概况格式无效。"))
                item_day = _date_value(item.get("trade_date"))
                if item_day is None or item_day not in selected_set:
                    continue
                if item_day in overview_by_day:
                    raise Rejected(Problem("read_failed", "市场广度历史返回重复交易日。"))
                overview_by_day[item_day] = item
            ladder_by_day = _ladder_stats_by_day(rows, selected_set)
            present_days = sorted(overview_by_day.keys() | ladder_by_day.keys())
            if set(present_days) != selected_set:
                raise Rejected(Problem("read_failed", "市场广度历史窗口缺少完整交易日记录。"))
            for day, item in overview_by_day.items():
                if not ladder_by_day.get(day) and not any(
                    item.get(key) is not None and item.get(key) != ""
                    for key in (
                        "advancing_count",
                        "declining_count",
                        "flat_count",
                        "limit_up_count",
                        "limit_down_count",
                        "today_amount",
                    )
                ):
                    raise Rejected(Problem("read_failed", "市场广度历史包含空壳交易日。"))
            records: list[MarketBreadth] = []
            for day in present_days:
                item = overview_by_day.get(day)
                if item is None:
                    core = _BreadthCore()
                    issues = [
                        Problem("missing_input", "当日市场概况缺失。", field=field_name)
                        for field_name in _BREADTH_CORE_FIELDS
                    ]
                else:
                    core, issues = _parse_breadth_core(
                        up_count=item.get("advancing_count"),
                        down_count=item.get("declining_count"),
                        flat_count=item.get("flat_count"),
                        limit_up_count=item.get("limit_up_count"),
                        limit_down_count=item.get("limit_down_count"),
                        total_amount=item.get("today_amount"),
                        missing_message="当日市场概况缺少该字段。",
                    )
                ladder = ladder_by_day.get(day) or _LadderStats(problems=_ladder_problems("当日涨跌停明细缺失。"))
                issues.extend(ladder.problems)
                records.append(_build_market_breadth(day, evidence, core, ladder, issues))
            return MarketBreadthHistory(evidence, tuple(records))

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

    def _security_info(self, security: Security, day: date, budget: Budget) -> tuple[str | None, bool | None]:
        matches = self._codes(security.market, day, budget).get(security.code)
        if not matches:
            return None, None
        row = _one(matches, security)
        name = row.name.strip() if row.name else None
        category = getattr(row, "category", None)
        return name or None, category == "a_share" if category and category != "unknown" else None

    def _quote_name(
        self, security: Security, day: date, budget: Budget
    ) -> tuple[str | None, bool | None, list[Problem]]:
        try:
            name, ordinary = self._security_info(security, day, budget)
            return name, ordinary, []
        except self._soft_errors:
            budget.remaining()
            return (
                None,
                None,
                [
                    Problem("read_failed", "涨跌停边界读取失败。", subject=security, field=field)
                    for field in ("upper_limit", "lower_limit")
                ],
            )

    def _snapshot(
        self,
        security: Security,
        raw: Any,
        name: str | None,
        ordinary: bool | None,
        issues: list[Problem],
        received_at: datetime | None = None,
    ) -> Quote:
        evidence = self._stamp(getattr(raw, "source_time", None))
        if received_at is not None:
            evidence = replace(evidence, received_at=received_at, trading_date=received_at.astimezone(BEIJING).date())
        actual_open = number(getattr(raw, "open_price", None), price=True)
        opening = actual_open if evidence.received_at.astimezone(BEIJING).time() >= time(9, 25) else None
        previous = number(getattr(raw, "pre_close_price", None), price=True)
        last = number(getattr(raw, "last_price", None), price=True)
        pct = (last / previous - 1) * 100 if previous and last else None
        upper, lower = (
            (None, None)
            if is_index(security)
            else _derived(previous, _ratio(security, name, ordinary, evidence.trading_date, historical=False))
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
        price = number(tick.price, price=True)
        if price is not None and (not price.is_finite() or price <= 0):
            price = None
        shares = tick.volume * 100 if type(tick.volume) is int and tick.volume >= 0 else None
        problem = None
        if price is None or shares is None:
            problem = Problem("missing_input", "正式竞价成交的价量不完整。", subject=security)
        return AuctionResult(security, self._stamp(at), session, price, shares, problem)

    def quote(self, security: Security, deadline: datetime, *, stop: StopSignal | None = None) -> Quote:
        """
        原生读取单只证券快照、涨跌停推算与五档盘口，分别保留采集依据。

        :param security: 目标沪深普通 A 股身份。
        :param deadline: 本次读取的绝对截止时点。
        :param stop: 可选协作停止信号。
        :return: 实时报价与五档盘口对象。
        :raises Rejected: 超时、证券缺失或上游失败时抛出。
        """
        code = market_symbol(security)
        index_mode = is_index(security)

        def collect(budget: Budget) -> Quote:
            day = self.clock.now().astimezone(BEIJING).date()
            if index_mode:
                try:
                    name, _ = self._security_info(security, day, budget)
                except self._soft_errors:
                    budget.remaining()
                    name = None
                ordinary, issues = False, []
            else:
                name, ordinary, issues = self._quote_name(security, day, budget)
            raw = _one(budget.read(lambda: self._client.quotes.get_snapshots([code])), security)
            result = self._snapshot(security, raw, name, ordinary, issues)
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
        按每批最多 80 股批量读取快照，不读五档；单个缺失逐项返回 Problem，公共失败抛 Rejected。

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

        def collect(budget: Budget) -> dict[Security, Quote | Problem]:
            day = self.clock.now().astimezone(BEIJING).date()
            result: dict[Security, Quote | Problem] = {}
            for offset in range(0, len(securities), 80):
                batch = securities[offset : offset + 80]
                names = (
                    {security: self._quote_name(security, day, budget) for security in batch if not is_index(security)}
                    if limits
                    else {}
                )
                codes = [market_symbol(security) for security in batch]
                response = budget.read(lambda codes=codes: self._client.quotes.get_snapshots(codes, on_missing="skip"))
                received_at = self.clock.now()
                records = _indexed(response)
                for security in batch:
                    if security not in records:
                        result[security] = _missing(security)
                        continue
                    name, ordinary, issues = names.get(security, (None, None, []))
                    quote = self._snapshot(security, records[security], name, ordinary, issues, received_at)
                    if is_index(security):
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

    def facts(
        self,
        security: Security,
        deadline: datetime,
        *,
        financial: bool = False,
        stop: StopSignal | None = None,
    ) -> SecurityFacts:
        """
        原生读取单只证券目录名称、分类与停牌位，按需附带单股财务股本及独立采集依据。

        :param security: 目标沪深普通 A 股身份。
        :param deadline: 本次读取的绝对截止时点。
        :param financial: 为真时读取流通股本与总股本（股）。
        :param stop: 可选协作停止信号。
        :return: 辅助事实对象，未知字段保持 None。
        :raises Rejected: 超时、证券缺失或上游失败时抛出。
        """
        code = market_symbol(security)
        index_mode = is_index(security)

        def collect(budget: Budget) -> SecurityFacts:
            day = self.clock.now().astimezone(BEIJING).date()
            name, ordinary = self._security_info(security, day, budget)
            if index_mode:
                return SecurityFacts(replace(security, name=name), self._stamp(), False, False, None)
            rows = budget.read(lambda: self._client.quotes.legacy([code]))
            raw = _one(rows, security) if rows else None
            bits = getattr(raw, "trading_status_raw", None)
            evidence = self._stamp(getattr(raw, "source_time", None))
            st = name.upper().startswith(("ST", "*ST", "SST", "S*ST")) if name else None
            result = SecurityFacts(replace(security, name=name), evidence, ordinary, st, _is_suspended(bits))
            if financial:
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
        按每批最多 80 股读取股本财务事实，并按需附带证券目录名称；不触发停牌位请求。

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
        financial = bool(set(fields) & _FINANCE_FIELDS)
        need_name = "name" in fields
        need_industry = "industry" in fields

        def collect(budget: Budget) -> dict[Security, SecurityFacts | Problem]:
            day = self.clock.now().astimezone(BEIJING).date()
            result: dict[Security, SecurityFacts | Problem] = {}
            if financial:
                stock_securities = tuple(sec for sec in securities if not is_index(sec))
                for security in securities:
                    if is_index(security):
                        result[security] = SecurityFacts(security, self._stamp(), False, False, None)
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
                    result[security] = SecurityFacts(security, self._stamp(), None, None, None)
            if need_name:
                for security, entry in list(result.items()):
                    if isinstance(entry, SecurityFacts):
                        name, ordinary = self._security_info(security, day, budget)
                        result[security] = replace(
                            entry,
                            stamp=self._stamp(),
                            security=replace(security, name=name),
                            ordinary_a_share=ordinary,
                        )
            if need_industry:
                for security, entry in list(result.items()):
                    if not isinstance(entry, SecurityFacts) or is_index(security):
                        continue
                    response = budget.read(lambda code=security.code: self._client.f10.stock_industry_rank(code))
                    if not response.ok:
                        raise Rejected(Problem("read_failed", "行业资料读取失败。"))
                    row = next((row for table in response.tables for row in table.rows if row.get("hy_name")), None)
                    if row is None:
                        continue
                    else:
                        evidence = self._stamp()
                        result[security] = replace(
                            entry,
                            stamp=evidence,
                            industry=str(row["hy_name"]).strip() or None,
                        )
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

        :param security: 目标沪深普通 A 股身份。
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
