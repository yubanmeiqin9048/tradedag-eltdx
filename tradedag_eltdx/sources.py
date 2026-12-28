from collections.abc import Callable
from datetime import date, datetime
from itertools import cycle
from struct import unpack_from
from typing import Any, Literal

from tradedag_sdk import Clock, Problem, Rejected, Security, etf_market_for, market_for, stock_market_for
from tradedag_sdk.sources import (
    ObservedMember,
    SourceObservation,
    SourceReadMode,
    SourcesCapability,
    SourceStrategy,
    StopSignal,
)

from .transport import Budget, RequestSlot
from .values import BEIJING

_ALL_A_SHARES = SourceStrategy("all_a_shares", "全市场（沪深普通 A 股）", point_in_time=False)
_ALL_ETFS = SourceStrategy("all_etfs", "全市场（沪深场内 ETF）", point_in_time=False)
_BOARD_MARKETS = {0: "SZ", 1: "SH"}
_BOARD_PAGE_SIZE = 80
_CODE_PAGE_SIZE = 1600

type BoardReader = Callable[[str, Budget], tuple[Security, ...]]


def native_board_reader() -> BoardReader:
    """
    惰性加载 MAC 板块查询。读取稳定排序的证券身份和名称，核对分页报文中的总数。

    :return: 按板块代码与读取预算查询候选名单的函数。
    """
    from eltdx.mac import MacConnection, SortOrder, SortType, convert_board_code
    from eltdx.mac.bitmap import RESP_BITMAP_SIZE
    from eltdx.mac.commands import BoardMembersQuotesCmd
    from eltdx.mac.hosts import MAC_HOSTS, MAC_PORT
    from eltdx.mac.models import MacQuoteField

    class BoardPage(BoardMembersQuotesCmd):
        total: int

        def parse_response(self, body: bytes) -> list[MacQuoteField]:
            self.total = unpack_from("<I", body, RESP_BITMAP_SIZE)[0]
            return super().parse_response(body)

    def read_board(board_code: str, budget: Budget) -> tuple[Security, ...]:
        hosts = cycle(MAC_HOSTS)
        protocol_code = convert_board_code(board_code)

        def collect() -> tuple[Security, ...]:
            members: list[Security] = []
            seen: set[tuple[int, str]] = set()
            total = None
            with MacConnection(next(hosts), MAC_PORT, min(4.0, budget.remaining())) as connection:
                while total is None or len(seen) < total:
                    budget.remaining()
                    command = BoardPage(protocol_code, SortType.CODE, len(seen), _BOARD_PAGE_SIZE, SortOrder.ASC)
                    rows = connection.execute(command)
                    if total is None:
                        total = command.total
                    if total != command.total or not rows or len(rows) > min(_BOARD_PAGE_SIZE, total - len(seen)):
                        raise ValueError("板块不存在或成分股名单不完整。")
                    for row in rows:
                        key = (row.market, row.code)
                        if key in seen or not row.code.isalnum():
                            raise ValueError("板块成分股记录无效或重复。")
                        seen.add(key)
                        market = market_for(row.code)
                        if market is not None and market == _BOARD_MARKETS.get(row.market):
                            members.append(Security(market, row.code, name=row.name))
            return tuple(members)

        return budget.read(collect)

    return read_board


class EltdxSourcesCapability(SourcesCapability):
    def __init__(
        self,
        clock: Clock,
        *,
        client: Any,
        slot: RequestSlot,
        board_codes: tuple[str, ...],
        board_reader: BoardReader | None,
    ) -> None:
        self._clock = clock
        self._client = client
        self._slot = slot
        self._boards = {f"board:{code}": code for code in board_codes}
        self._strategies = (
            _ALL_A_SHARES,
            _ALL_ETFS,
            *(
                SourceStrategy(strategy_id, f"通达信板块 {code}", point_in_time=False)
                for strategy_id, code in self._boards.items()
            ),
        )
        self._board_reader = board_reader

    def strategies(self) -> tuple[SourceStrategy, ...]:
        """
        返回启动时已确定的策略目录，供宿主的来源节点选择。
        """
        return self._strategies

    def _market_members(
        self,
        budget: Budget,
        *,
        category: str,
        market_lookup: Callable[[str], Literal["SH", "SZ"] | None],
    ) -> tuple[Security, ...]:
        members: list[Security] = []
        for exchange in ("sh", "sz"):
            total = budget.read(lambda exchange=exchange: self._client.codes.count(exchange))
            if type(total) is not int or total <= 0:
                raise ValueError("证券代码表总数无效。")
            seen: set[str] = set()
            while len(seen) < total:
                offset = len(seen)
                rows = budget.read(
                    lambda exchange=exchange, offset=offset: self._client.codes.list(
                        exchange, start=offset, limit=_CODE_PAGE_SIZE
                    )
                )
                if not isinstance(rows, (list, tuple)) or not rows or len(rows) > min(_CODE_PAGE_SIZE, total - offset):
                    raise ValueError("证券代码表分页不完整。")
                for row in rows:
                    code = row.code
                    if row.exchange != exchange or not isinstance(code, str) or not code or code in seen:
                        raise ValueError("证券代码表包含无效或重复的证券。")
                    seen.add(code)
                    market = market_lookup(code)
                    if row.category == category and market is not None and market.lower() == exchange:
                        members.append(Security(market, code, name=row.name))
        return tuple(members)

    def read(
        self,
        strategy_id: str,
        trading_date: date,
        as_of: datetime,
        deadline: datetime,
        *,
        observed: tuple[ObservedMember, ...] = (),
        mode: SourceReadMode = "live",
        stop: StopSignal | None = None,
    ) -> SourceObservation:
        """
        读取一次完整名单，失败时返回脱敏问题并使用宿主默认重试间隔；超时仅依据真实墙钟与 `deadline`。
        """
        del observed, mode
        as_of_bj = as_of.astimezone(BEIJING)
        today_bj = self._clock.now().astimezone(BEIJING).date()
        if trading_date != as_of_bj.date() or trading_date > today_bj:
            return SourceObservation(
                "failed",
                problem=Problem("invalid", "请求交易日须与评估时点北京自然日一致且不晚于当前交易日。"),
            )
        board = self._boards.get(strategy_id)
        board_reader = self._board_reader
        if strategy_id == _ALL_A_SHARES.strategy_id:

            def collect(budget: Budget) -> tuple[Security, ...]:
                return self._market_members(budget, category="a_share", market_lookup=stock_market_for)
        elif strategy_id == _ALL_ETFS.strategy_id:

            def collect(budget: Budget) -> tuple[Security, ...]:
                return self._market_members(budget, category="etf", market_lookup=etf_market_for)
        elif board is not None and board_reader is not None:

            def collect(budget: Budget) -> tuple[Security, ...]:
                return board_reader(board, budget)
        else:
            return SourceObservation("failed", problem=Problem("invalid", "未知的 Eltdx 选股来源策略。"))

        try:
            members = self._slot.run(deadline, collect, stop=stop)
        except Rejected as exc:
            return SourceObservation("failed", problem=exc.problem)
        return SourceObservation(
            "complete",
            members=members,
            received_at=as_of_bj,
            available_at=as_of_bj,
            replace=True,
        )
