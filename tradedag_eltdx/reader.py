from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, time
from decimal import Decimal
from itertools import cycle
from typing import Any, Literal

from tradedag_sdk import (
    Bar,
    BookLevel,
    CapitalChanges,
    Clock,
    HistoricalDailyBars,
    HistoricalDayFacts,
    HistoricalIntraday,
    HistoricalTrades,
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
from tradedag_sdk.market import AuctionResult, AuctionSession, DragonBoard, MarketCapability, StopSignal

from .historical import (
    CENT as _CENT,
)
from .historical import (
    CHINEXT_CODE_PREFIXES as _CHINEXT_CODE_PREFIXES,
)
from .historical import (
    CHINEXT_LIMIT_REFORM_DATE as _CHINEXT_LIMIT_REFORM_DATE,
)
from .historical import (
    RISK_WARNING_LIMIT_REFORM_DATE as _RISK_WARNING_LIMIT_REFORM_DATE,
)
from .historical import (
    RISK_WARNING_NAME_PREFIXES as _RISK_WARNING_NAME_PREFIXES,
)
from .historical import (
    STAR_MARKET_CODE_PREFIX as _STAR_MARKET_CODE_PREFIX,
)
from .historical import (
    DirectoryInfo as _DirectoryInfo,
)
from .historical import (
    DirectoryInvalid as _DirectoryInvalid,
)
from .historical import (
    HistoricalEntityCache,
    Prices,
    block_full_code,
    has_preceding_morning_close,
    index_batch_blocks,
    read_capital_changes,
    read_daily_bars_range,
    read_historical_day_facts,
    read_historical_trades,
    read_intraday_bars,
    read_intraday_bars_many,
    select_final_morning_auction_point,
)
from .historical import (
    auction_price as _auction_price,
)
from .historical import (
    bar_interval as _interval,
)
from .historical import (
    indexed_records as _indexed,
)
from .historical import (
    parse_date_value as _date_value,
)
from .historical import (
    parse_positive_decimal as _parse_positive_decimal,
)
from .historical import (
    quantize as _quantize,
)
from .transport import Budget, EltdxErrorTypes, RequestSlot
from .values import BEIJING, check_identity, make_stamp, market_symbol, number, symbol

type MacQuoteReader = Callable[[tuple[Security, ...], tuple[str, ...], Budget], dict[Security, dict[str, Any]]]
type BelongBoardReader = Callable[[tuple[Security, ...], Budget], dict[Security, frozenset[str]]]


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
_ADJUST = {"none": "none", "forward": "qfq", "backward": "hfq"}
_IOPV_QUANT = Decimal("0.0001")
_MAC_MARKETS: dict[str, int] = {"SZ": 0, "SH": 1}
_EXCHANGE_BY_ID: dict[int, Literal["SH", "SZ"]] = {0: "SZ", 1: "SH"}
_MAC_BATCH_SIZE = 80
_T0_TAG_BIT = 0x80000
_STAR_ETF_CODE_PREFIXES = ("588", "589")
_UNPRICED_NAME_PREFIXES = ("N", "C", "S")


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
        self._historical_entity_cache = HistoricalEntityCache()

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
        from tradedag_sdk.market import LimitBasis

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

    def _session_date(self, budget: Budget) -> date | None:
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
            or (page.trading_date is None and matches[0].trade_datetime is None and self._session_date(budget) != day)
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
                flow_map: dict[str, Any] = {}
                if "main_net_inflow" in fields and received_at.astimezone(BEIJING).time() >= time(9, 30):
                    flow_targets = tuple(sec for sec in valid_batch if sec in records and not is_index_security(sec))
                    if flow_targets:
                        flow_codes = [symbol(sec) for sec in flow_targets]
                        if len(flow_codes) == 1:
                            raw_flow = budget.read(lambda code=flow_codes[0]: self._client.money_flow.daily(code))
                            if raw_flow is not None and (key := block_full_code(raw_flow)) is not None:
                                flow_map[key] = raw_flow
                        else:
                            batch_flow = budget.read(lambda codes=flow_codes: self._client.money_flow.daily(codes))
                            flow_map = index_batch_blocks(batch_flow)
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
                        flow = flow_map.get(symbol(security))
                        if flow is not None:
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
            if series_day is None and self._session_date(budget) != day:
                return None, None, False
            now_bj = received_at.astimezone(BEIJING)
            max_seconds = now_bj.hour * 3600 + now_bj.minute * 60 + now_bj.second + 60
            final_point = select_final_morning_auction_point(points, max_time_seconds=max_seconds)
            if final_point is None:
                return None, None, False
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
                page_now_bj = received.received_at.astimezone(BEIJING)
                preceded_by_morning_close = offset == 0 and has_preceding_morning_close(page.bars)
                for idx, raw in enumerate(reversed(page.bars)):
                    start, end = _interval(
                        raw,
                        spec.period,
                        now_bj=page_now_bj,
                        is_latest=(offset == 0 and idx == 0),
                        preceded_by_morning_close=preceded_by_morning_close,
                    )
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

    def _preload_directory(self, security: Security, budget: Budget) -> None:
        day = self.clock.now().astimezone(BEIJING).date()
        try:
            self._security_info(security, day, budget)
        except _DirectoryInvalid as exc:
            raise Rejected(exc.problem) from None

    def intraday_bars(
        self,
        security: Security,
        trading_date: date,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> HistoricalIntraday:
        """
        读取指定证券单个历史交易日的升序 1 分钟序列；完整落在近期 1 分钟窗口内时优先读取原生 OHLC K 线，
        跨出滚动窗口或触及窗口最旧边界时自动回退至按日 240 点历史分时接口，停牌或无成交日返回合法空序列。

        :raises Rejected: 超时、日期不符、证券不受支持或上游失败时抛出。
        """
        code = market_symbol(security)
        ident = Security(security.market, security.code)

        def collect(budget: Budget) -> HistoricalIntraday:
            self._preload_directory(ident, budget)
            return read_intraday_bars(
                self._client,
                security=ident,
                code=code,
                trading_date=trading_date,
                now_bj=self.clock.now().astimezone(BEIJING),
                stamp_factory=self._stamp,
                budget=budget,
            )

        return self._slot.run(deadline, collect, stop=stop)

    def intraday_bars_many(
        self,
        securities: tuple[Security, ...],
        trading_date: date,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> dict[Security, HistoricalIntraday | Problem]:
        """
        批量读取指定历史交易日的升序 1 分钟序列，序列口径与 `intraday_bars` 完全一致。
        外层仍在单一请求槽内执行，内部使用上游原生批量接口并发拉取分页与分时序列。
        """
        unique = tuple(dict.fromkeys(Security(sec.market, sec.code) for sec in securities))
        for security in unique:
            market_symbol(security)
        if not unique:
            return {}

        def collect(budget: Budget) -> dict[Security, HistoricalIntraday | Problem]:
            day = self.clock.now().astimezone(BEIJING).date()
            directory_ok: list[Security] = []
            result: dict[Security, HistoricalIntraday | Problem] = {}
            for sec in unique:
                budget.remaining()
                try:
                    self._security_info(sec, day, budget)
                except _DirectoryInvalid as exc:
                    result[sec] = exc.problem
                except Rejected as exc:
                    if exc.problem.code in ("missing_input", "unsupported"):
                        result[sec] = exc.problem
                    else:
                        raise
                else:
                    directory_ok.append(sec)
            if directory_ok:
                result.update(
                    read_intraday_bars_many(
                        self._client,
                        securities=tuple(directory_ok),
                        trading_date=trading_date,
                        now_bj=self.clock.now().astimezone(BEIJING),
                        stamp_factory=self._stamp,
                        budget=budget,
                        transport_errors=self._errors.transport_errors,
                        soft_errors=self._historical_soft_errors,
                    )
                )
            return result

        return self._slot.run(deadline, collect, stop=stop)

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
        分页读取指定证券在 `[start_date, end_date]` 闭区间的不复权历史日线，升序返回；
        普通 A 股无在市日线时分页回退读取退市证券历史日线，非退市软缺失返回空序列且 `delisted=False`。

        :raises Rejected: 区间非法、超时、证券不受支持或上游失败时抛出。
        """
        code = market_symbol(security)
        ident = Security(security.market, security.code)
        if start_date > end_date:
            raise Rejected(Problem("invalid", "历史日线起止日期无效。", subject=ident))

        def collect(budget: Budget) -> HistoricalDailyBars:
            self._preload_directory(ident, budget)
            return read_daily_bars_range(
                self._client,
                security=ident,
                code=code,
                start_date=start_date,
                end_date=end_date,
                stamp_factory=self._stamp,
                budget=budget,
                transport_errors=self._errors.transport_errors,
                soft_errors=self._historical_soft_errors,
            )

        return self._slot.run(deadline, collect, stop=stop)

    def capital_changes(
        self,
        security: Security,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
    ) -> CapitalChanges:
        """
        读取指定证券按生效除权日升序排列的除权除息与股本变动记录；参考指数直接返回空集合。

        :raises Rejected: 超时、证券不受支持或上游失败时抛出。
        """
        code = market_symbol(security)
        ident = Security(security.market, security.code)
        if is_index_security(ident):
            if (stop is not None and stop.is_set()) or deadline <= self.clock.now():
                raise Rejected(Problem("timeout", "数据读取已截止。"))
            return CapitalChanges(ident, self._stamp(), ())

        return self._slot.run(
            deadline,
            lambda budget: read_capital_changes(
                self._client,
                security=ident,
                code=code,
                stamp_factory=self._stamp,
                budget=budget,
            ),
            stop=stop,
        )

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

        :raises Rejected: 无可用历史分笔或返回日期不符时抛出 `missing_input`，传输或协议异常抛出 `read_failed`/`timeout`。
        """
        code = market_symbol(security)
        ident = Security(security.market, security.code)

        def collect(budget: Budget) -> HistoricalTrades:
            self._preload_directory(ident, budget)
            return read_historical_trades(
                self._client,
                security=ident,
                code=code,
                trading_date=trading_date,
                stamp_factory=self._stamp,
                budget=budget,
            )

        return self._slot.run(deadline, collect, stop=stop)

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
        单个成员目录精度不符时逐项返回 `Problem("read_failed")`；单个增强子查询缺失或软失败仅留空对应字段。

        :raises Rejected: 证券不受支持、超时或公共传输失败时抛出。
        """
        securities = tuple(dict.fromkeys(Security(sec.market, sec.code) for sec in securities))
        for security in securities:
            market_symbol(security)
        if not securities:
            return {}

        return self._slot.run(
            deadline,
            lambda budget: read_historical_day_facts(
                self._client,
                securities=securities,
                trading_date=trading_date,
                now_bj=self.clock.now().astimezone(BEIJING),
                load_directory_info=self._security_info,
                stamp_factory=self._stamp,
                budget=budget,
                transport_errors=self._errors.transport_errors,
                soft_errors=self._historical_soft_errors,
                entity_cache=self._historical_entity_cache,
            ),
            stop=stop,
        )
