import importlib
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime
from queue import Queue
from threading import Lock, Thread
from typing import Any

from tradedag_sdk import Clock, Problem, Rejected, logger
from tradedag_sdk.market import StopSignal

REQUEST_TIMEOUT = 8.0
_SERVER_COUNT = 2
_CONNECTIONS_PER_SERVER = 2
_HEARTBEAT_INTERVAL = 30.0
_STOP_POLL_INTERVAL = 0.05
_FAILED_POOL_STATES = frozenset({"FAILED", "FAILED_CLOSING", "FAILED_CLOSED"})


@dataclass(frozen=True)
class EltdxErrorTypes:
    eltdx_errors: tuple[type[BaseException], ...] = ()
    transport_errors: tuple[type[BaseException], ...] = (OSError,)
    timeout_errors: tuple[type[BaseException], ...] = (TimeoutError,)


def load_eltdx_errors(*, required: bool = True) -> EltdxErrorTypes:
    """
    按需导入 `eltdx.exceptions` 并返回异常分类集合。

    :param required: 为真时缺少 `eltdx` 抛出导入异常；为假时退回标准网络异常集合。
    :return: 分类后的异常元组集合。
    :raises ImportError: `required` 为真且运行环境未安装 `eltdx` 时抛出。
    """
    try:
        exceptions = importlib.import_module("eltdx.exceptions")
    except ImportError:
        if required:
            raise
        return EltdxErrorTypes()
    eltdx_error = exceptions.EltdxError
    transport_error = exceptions.TransportError
    timeout_error = exceptions.ResponseTimeoutError
    return EltdxErrorTypes(
        eltdx_errors=(eltdx_error,),
        transport_errors=(transport_error, OSError),
        timeout_errors=(timeout_error, TimeoutError),
    )


def _timeout() -> Rejected:
    return Rejected(Problem("timeout", "数据读取已截止。"))


def _fail_masked(done: Future[Any]) -> None:
    done.set_exception(Rejected(Problem("read_failed", "上游响应无法读取。")))


def _pool_state_name(transport: Any) -> str | None:
    if transport is None:
        return None
    diagnostics = getattr(transport, "diagnostics", None)
    state = getattr(diagnostics, "state", None)
    name = getattr(state, "name", None)
    return name if isinstance(name, str) else None


def _is_failed_transport(transport: Any) -> bool:
    return _pool_state_name(transport) in _FAILED_POOL_STATES


def _safe_close_resource(
    resource: Any,
    method: str,
    operation: str,
    close_errors: tuple[type[BaseException], ...],
) -> None:
    closer = getattr(resource, method, None)
    if not callable(closer):
        return
    try:
        closer()
    except close_errors as exc:
        logger.warning(
            "eltdx.close_failed",
            plugin_id="eltdx",
            operation=operation,
            error_code=type(exc).__name__,
        )


def _safe_close_client(client: Any, close_errors: tuple[type[BaseException], ...]) -> None:
    closer = getattr(client, "close", None)
    if not callable(closer):
        return
    try:
        closer()
    except close_errors as exc:
        logger.warning(
            "eltdx.close_failed",
            plugin_id="eltdx",
            operation="client.close",
            error_code=type(exc).__name__,
        )
        _safe_close_resource(getattr(client, "money_flow", None), "close", "money_flow.close", close_errors)
        _safe_close_resource(getattr(client, "auctions", None), "_close", "auctions.close", close_errors)


class ClientSession:
    """
    托管上游 `TdxClient` 生命周期；当主池或专用子池进入不可恢复的 `FAILED*` 状态时自动关闭并重建恢复。
    """

    def __init__(
        self,
        factory: Callable[[], Any],
        *,
        initial: Any = None,
        errors: EltdxErrorTypes | None = None,
        recyclable: bool = True,
    ) -> None:
        self._factory = factory
        self._client: Any = initial
        self._errors = errors or EltdxErrorTypes()
        self._recyclable = recyclable
        self._lock = Lock()

    def current(self) -> Any:
        """
        返回当前可用客户端实例；未创建时按工厂创建，检测到池失效时先执行自愈重建。
        """
        with self._lock:
            if self._client is None:
                self._client = self._factory()
            else:
                self._repair_locked(operation="pre_call")
                if self._client is None:
                    self._client = self._factory()
            return self._client

    def repair_if_unhealthy(self, *, operation: str = "pool") -> bool:
        """
        检查主池及竞价/资金流专用子池状态；若存在 `FAILED*` 状态则隔离复位或重建主客户端。

        :param operation: 记录在脱敏日志中的触发阶段标识。
        :return: 是否执行了重建或子池复位动作。
        """
        with self._lock:
            return self._repair_locked(operation=operation)

    def _repair_locked(self, *, operation: str) -> bool:
        client = self._client
        if client is None:
            return False
        if _is_failed_transport(getattr(client, "transport", None)):
            if not self._recyclable:
                return False
            self._client = None
            _safe_close_client(client, self._errors.transport_errors)
            logger.warning("eltdx.pool_recycled", plugin_id="eltdx", operation=operation)
            return True
        repaired = False
        auctions = getattr(client, "auctions", None)
        if _is_failed_transport(getattr(auctions, "_dedicated_transport", None)):
            _safe_close_resource(auctions, "_close", "auctions.close", self._errors.transport_errors)
            logger.warning("eltdx.pool_recycled", plugin_id="eltdx", operation="auctions")
            repaired = True
        money_flow = getattr(client, "money_flow", None)
        if _is_failed_transport(getattr(money_flow, "_dedicated_transport", None)) or _is_failed_transport(
            getattr(money_flow, "_preferred_transport", None)
        ):
            _safe_close_resource(money_flow, "close", "money_flow.close", self._errors.transport_errors)
            logger.warning("eltdx.pool_recycled", plugin_id="eltdx", operation="money_flow")
            repaired = True
        return repaired

    def close(self) -> None:
        """
        安全关闭当前托管客户端及全部子池；可重复调用且在底层池已失效时仍完成清理。
        """
        with self._lock:
            client = self._client
            self._client = None
        if client is not None:
            _safe_close_client(client, self._errors.transport_errors)


class Budget:
    """
    单次读取共享的单调截止计时器；排队、分页与最多一次网络重试均计入同一预算。
    """

    def __init__(
        self,
        clock: Clock,
        deadline: datetime,
        *,
        stop: StopSignal | None = None,
        errors: EltdxErrorTypes | None = None,
        session: ClientSession | None = None,
    ) -> None:
        self.clock = clock
        self._end = clock.monotonic() + (deadline - clock.now()).total_seconds()
        self._stop = stop
        self._errors = errors or EltdxErrorTypes()
        self._session = session

    def remaining(self) -> float:
        """
        返回仍可用于传输或等待的剩余秒数；小于等于零或停止信号已置位时立即超时拒收。

        :return: 大于零的剩余秒数。
        :raises Rejected: 已超过截止时间或收到停止信号时抛出 `timeout`。
        """
        if self._stop is not None and self._stop.is_set():
            raise _timeout()
        left = self._end - self.clock.monotonic()
        if left <= 0:
            raise _timeout()
        return left

    @property
    def client(self) -> Any:
        """
        返回当前健康的托管客户端实例，供需要独立软隔离异常的子查询使用。
        """
        if self._session is None:
            raise AssertionError("Budget 缺少受管客户端会话。")
        return self._session.current()

    def repair_if_unhealthy(self, *, operation: str = "subpool") -> bool:
        """
        在软隔离异常路径后触发池健康检查与必要重建。
        """
        return self._session.repair_if_unhealthy(operation=operation) if self._session is not None else False

    def call[T](self, operation: Callable[[Any], T]) -> T:
        """
        通过托管会话执行单次上游客户端调用；遇传输异常或连接池进入失效态时自动自愈并最多重试一次。

        :param operation: 接收当前 `TdxClient` 实例的调用闭包。
        :return: 原生调用返回值。
        :raises Rejected: 重试仍超时抛出 `timeout`，传输或池失效抛出 `read_failed`。
        """
        session = self._session
        if session is None:
            raise AssertionError("Budget 缺少受管客户端会话。")
        for attempt in range(2):
            self.remaining()
            client = session.current()
            try:
                value = operation(client)
            except self._errors.transport_errors as exc:
                session.repair_if_unhealthy(operation="transport_error")
                if attempt:
                    logger.exception("eltdx.transport_failed", plugin_id="eltdx", attempt=attempt + 1)
                    if isinstance(exc, self._errors.timeout_errors):
                        raise _timeout() from None
                    raise Rejected(Problem("read_failed", "上游数据读取失败。")) from None
                continue
            if session.repair_if_unhealthy(operation="post_call"):
                if attempt:
                    logger.warning("eltdx.pool_unhealthy", plugin_id="eltdx", attempt=attempt + 1)
                    raise Rejected(Problem("read_failed", "上游数据读取失败。"))
                continue
            return value
        raise AssertionError

    def read[T](self, operation: Callable[[], T]) -> T:
        """
        执行单次独立原生调用（如 MAC 短连接），遇到传输异常最多重试一次，协议错误不重试并屏蔽敏感细节。

        :param operation: 无参原生调用闭包。
        :return: 原生调用返回值。
        :raises Rejected: 重试仍超时抛出 `timeout`，传输失败抛出 `read_failed`。
        """
        for attempt in range(2):
            self.remaining()
            try:
                return operation()
            except self._errors.transport_errors as exc:
                if attempt:
                    logger.exception("eltdx.transport_failed", plugin_id="eltdx", attempt=attempt + 1)
                    if isinstance(exc, self._errors.timeout_errors):
                        raise _timeout() from None
                    raise Rejected(Problem("read_failed", "上游数据读取失败。")) from None
        raise AssertionError


def native_client(server: str) -> Any:
    """
    惰性导入 `eltdx` 并通过上游标准工厂创建多主站连接池客户端；不主动探测主机，启用空闲低优先级心跳保活。

    :param server: 可选 `主机:端口`；空字符串表示使用上游默认主机列表（2 台主站 × 每台 2 连接）。
    :return: 配置完成的 `eltdx.TdxClient` 实例。
    :raises ImportError: 运行环境未安装 `eltdx` 时抛出。
    """
    eltdx_mod = importlib.import_module("eltdx")
    hosts = [server] if server else None
    return eltdx_mod.TdxClient.from_hosts(
        hosts=hosts,
        timeout=REQUEST_TIMEOUT,
        server_count=_SERVER_COUNT,
        connections_per_server=_CONNECTIONS_PER_SERVER,
        probe_hosts=False,
        heartbeat_interval=_HEARTBEAT_INTERVAL,
    )


class RequestSlot:
    """
    复用单一常驻工作线程串行执行实际网络读取；调用方超时或停止时不提前释放槽，避免原生状态竞争。
    """

    def __init__(
        self,
        clock: Clock,
        *,
        errors: EltdxErrorTypes | None = None,
        session: ClientSession | None = None,
    ) -> None:
        self.clock = clock
        self._errors = errors or EltdxErrorTypes()
        self._session = session
        self._slot = Lock()
        self._queue: Queue[tuple[Budget, Callable[[Budget], Any], Future[Any]] | None] = Queue(maxsize=1)
        self._worker: Thread | None = None

    def _loop(self) -> None:
        while (item := self._queue.get()) is not None:
            budget, operation, done = item
            try:
                value = operation(budget)
                done.set_result(value)
            except Rejected as exc:
                done.set_exception(exc)
            except Exception:
                logger.exception("eltdx.request_failed", plugin_id="eltdx")
                _fail_masked(done)
            finally:
                self._slot.release()

    def drain(self) -> None:
        """
        等待在途原生读取结束并回收常驻工作线程；可重复调用。
        """
        with self._slot:
            worker = self._worker
            if worker is not None:
                self._queue.put(None)
                self._worker = None
        if worker is not None:
            worker.join()

    def run[T](
        self,
        deadline: datetime,
        operation: Callable[[Budget], T],
        *,
        stop: StopSignal | None = None,
    ) -> T:
        """
        按单调预算占用请求槽执行一次完整读取；调用方超时或收到停止信号后迟到返回值不交付。

        :param deadline: 本次调用的绝对截止时点。
        :param operation: 接收 `Budget` 并执行读取的闭包。
        :param stop: 可选协作停止信号。
        :return: 原生读取结果。
        :raises Rejected: 超时、停止或上游异常时抛出脱敏错误。
        """
        budget = Budget(self.clock, deadline, stop=stop, errors=self._errors, session=self._session)
        while True:
            wait = budget.remaining()
            step = min(wait, _STOP_POLL_INTERVAL) if stop is not None else wait
            if self._slot.acquire(timeout=step):
                break
            if stop is None:
                raise _timeout()
        submitted = False
        try:
            budget.remaining()
            if self._worker is None:
                self._worker = Thread(target=self._loop, name="eltdx-market-request", daemon=True)
                self._worker.start()
            done: Future[T] = Future()
            self._queue.put((budget, logger.wrap(operation), done))
            submitted = True
        finally:
            if not submitted:
                self._slot.release()
        while True:
            wait = budget.remaining()
            step = min(wait, _STOP_POLL_INTERVAL) if stop is not None else wait
            try:
                value = done.result(timeout=step)
                break
            except TimeoutError:
                if stop is None:
                    raise _timeout() from None
        budget.remaining()
        return value
