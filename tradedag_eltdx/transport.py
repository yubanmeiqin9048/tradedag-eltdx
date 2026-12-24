import importlib
from collections.abc import Callable
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime
from queue import Queue
from threading import Lock, Thread
from typing import Any

from app.plugin_api import Clock, Problem, Rejected, logger
from app.plugin_api.market import StopSignal

_REQUEST_TIMEOUT = 4.0


@dataclass(frozen=True)
class EltdxErrorTypes:
    eltdx_errors: tuple[type[BaseException], ...] = ()
    transport_errors: tuple[type[BaseException], ...] = (OSError,)
    timeout_errors: tuple[type[BaseException], ...] = (TimeoutError,)

    def is_timeout(self, exc: BaseException) -> bool:
        if isinstance(exc, self.timeout_errors):
            return True
        if not isinstance(exc, self.transport_errors):
            return False
        cause = exc.__cause__
        if isinstance(cause, TimeoutError) or isinstance(getattr(cause, "reason", None), TimeoutError):
            return True
        return str(exc).startswith("TQLEX request timed out")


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


class Budget:
    """
    单次读取共享的单调截止计时器；排队、分页与最多一次网络重试均计入同一预算。
    """

    def __init__(
        self,
        clock: Clock,
        deadline: datetime,
        seconds: float,
        *,
        stop: StopSignal | None = None,
        errors: EltdxErrorTypes | None = None,
    ) -> None:
        self.clock = clock
        self._end = clock.monotonic() + min(seconds, (deadline - clock.now()).total_seconds())
        self._stop = stop
        self._errors = errors or EltdxErrorTypes()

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

    def read[T](self, operation: Callable[[], T]) -> T:
        """
        执行单次原生调用，遇到传输异常最多重试一次，协议错误不重试并屏蔽敏感细节。

        :param operation: 无参原生调用闭包。
        :return: 原生调用返回值。
        :raises Rejected: 重试仍超时抛出 `timeout`，传输失败抛出 `read_failed`。
        """
        for attempt in range(2):
            self.remaining()
            try:
                return operation()
            except self._errors.transport_errors as exc:
                is_timeout = self._errors.is_timeout(exc)
                wrapped_timeout = is_timeout and not isinstance(exc, self._errors.timeout_errors)
                if attempt or wrapped_timeout:
                    logger.exception("eltdx.transport_failed", plugin_id="eltdx", attempt=attempt + 1)
                    if is_timeout:
                        raise _timeout() from None
                    raise Rejected(Problem("read_failed", "上游数据读取失败。")) from None
        raise AssertionError


_active_budget: ContextVar[Budget | None] = ContextVar("eltdx_request_budget", default=None)


class BudgetSocket:
    """
    复用固定超时的原生 TCP 连接；仅在未建连或传输异常时重连，不在剩余预算缩短时主动拆链重做 DNS。
    """

    def __init__(
        self,
        server: str,
        *,
        default_hosts: tuple[str, ...] | None = None,
        resolve_hosts: Callable[[tuple[str, ...]], Any] | None = None,
        socket_factory: Callable[..., Any] | None = None,
        transport_errors: tuple[type[BaseException], ...] | None = None,
    ) -> None:
        self._server = server
        self._default_hosts = default_hosts
        self._resolve_hosts = resolve_hosts
        self._socket_factory = socket_factory
        self._transport_errors = transport_errors
        self._socket: Any = None

    def _ensure_bindings(
        self,
    ) -> tuple[tuple[str, ...], Callable[[tuple[str, ...]], Any], Callable[..., Any], tuple[type[BaseException], ...]]:
        need_default_hosts = not self._server and self._default_hosts is None
        hosts_mod: Any = None
        if need_default_hosts or self._resolve_hosts is None:
            hosts_mod = importlib.import_module("eltdx.hosts")
        if need_default_hosts:
            self._default_hosts = tuple(hosts_mod.DEFAULT_HOSTS)
        if self._resolve_hosts is None:
            self._resolve_hosts = hosts_mod.resolve_hosts
        if self._socket_factory is None:
            self._socket_factory = importlib.import_module("eltdx.transport").SocketTransport
        if self._transport_errors is None:
            self._transport_errors = load_eltdx_errors(required=False).transport_errors
        hosts = (self._server,) if self._server else (self._default_hosts or ())
        return hosts, self._resolve_hosts, self._socket_factory, self._transport_errors

    def _for_request(self) -> Any:
        if self._socket is not None:
            return self._socket
        hosts, resolver, factory, _ = self._ensure_bindings()
        endpoints = resolver(hosts)
        if (budget := _active_budget.get()) is not None:
            budget.remaining()
        addresses = [f"[{e.address}]:{e.port}" if ":" in e.address else f"{e.address}:{e.port}" for e in endpoints]
        if not addresses:
            raise ValueError("未解析到行情地址。")
        self._socket = factory(hosts=addresses, timeout=_REQUEST_TIMEOUT, heartbeat_interval=None)
        return self._socket

    def execute(self, command: int, payload: dict[str, Any] | None = None) -> Any:
        """
        执行二进制协议命令；传输异常时关闭当前连接并向上抛出以触发重试。
        """
        _, _, _, transport_errors = self._ensure_bindings()
        socket = self._for_request()
        try:
            return socket.execute(command, payload)
        except transport_errors:
            self.close()
            raise

    def connect(self) -> None:
        """
        主动建立底层 TCP 连接；传输异常时清理连接引用。
        """
        _, _, _, transport_errors = self._ensure_bindings()
        try:
            self._for_request().connect()
        except transport_errors:
            self.close()
            raise

    def close(self) -> None:
        """
        关闭并释放已建立的底层连接；未建连时为空操作。
        """
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def request(self, command: str) -> str:
        """
        执行文本协议请求；传输异常时关闭连接并向上抛出。
        """
        _, _, _, transport_errors = self._ensure_bindings()
        try:
            return self._for_request().request(command)
        except transport_errors:
            self.close()
            raise

    def poll_push(self, timeout: float | None = 0.0, *, parse: bool = False) -> Any:
        """
        调用底层接口轮询推送。未连接时返回 None。
        """
        return self._socket.poll_push(timeout, parse=parse) if self._socket is not None else None

    @property
    def server_date(self) -> date | None:
        """
        返回当前复用连接最近一次心跳或握手确认的服务器交易日期，未建连或未知时返回 None。
        """
        if self._socket is None:
            return None
        heartbeat = getattr(self._socket, "last_heartbeat", None)
        hb_date = getattr(heartbeat, "server_date", None)
        if type(hb_date) is date:
            return hb_date
        handshake = getattr(self._socket, "last_handshake", None)
        for field in ("server_date_1", "server_date_2"):
            hs_date = getattr(handshake, field, None)
            if type(hs_date) is date:
                return hs_date
        return None


def native_client(server: str) -> Any:
    """
    惰性导入 `eltdx` 并创建复用长连接的同步客户端；不探测主机、不启动心跳。

    :param server: 可选 `主机:端口`；空字符串表示使用 SDK 默认主机列表。
    :return: 配置完成的 `eltdx.TdxClient` 实例。
    :raises ImportError: 运行环境未安装 `eltdx` 时抛出。
    """
    eltdx_mod = importlib.import_module("eltdx")
    hosts_mod = importlib.import_module("eltdx.hosts")
    transport_mod = importlib.import_module("eltdx.transport")
    errors = load_eltdx_errors(required=True)
    socket = BudgetSocket(
        server,
        default_hosts=tuple(hosts_mod.DEFAULT_HOSTS),
        resolve_hosts=hosts_mod.resolve_hosts,
        socket_factory=transport_mod.SocketTransport,
        transport_errors=errors.transport_errors,
    )
    return eltdx_mod.TdxClient(transport=socket, probe_hosts=False, heartbeat_interval=None)


class RequestSlot:
    """
    复用单一常驻工作线程串行执行实际网络读取；调用方超时不释放槽，避免原生并发冲突。
    """

    def __init__(self, clock: Clock, *, errors: EltdxErrorTypes | None = None) -> None:
        self.clock = clock
        self._errors = errors or EltdxErrorTypes()
        self._slot = Lock()
        self._queue: Queue[tuple[Budget, Callable[[Budget], Any], Future[Any]] | None] = Queue(maxsize=1)
        self._worker: Thread | None = None

    def _loop(self) -> None:
        while (item := self._queue.get()) is not None:
            budget, operation, done = item
            token = _active_budget.set(budget)
            try:
                value = operation(budget)
                done.set_result(value)
            except Rejected as exc:
                done.set_exception(exc)
            except Exception:
                logger.exception("eltdx.request_failed", plugin_id="eltdx")
                _fail_masked(done)
            finally:
                _active_budget.reset(token)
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
        seconds: float = 15,
        stop: StopSignal | None = None,
    ) -> T:
        """
        按单调预算占用请求槽执行一次完整读取；调用方停止等待后迟到返回值不交付。

        :param deadline: 本次调用的绝对截止时点。
        :param operation: 接收 `Budget` 并执行读取的闭包。
        :param seconds: 单次原生读取上限秒数。
        :param stop: 可选协作停止信号。
        :return: 原生读取结果。
        :raises Rejected: 超时、停止或上游异常时抛出脱敏错误。
        """
        budget = Budget(self.clock, deadline, seconds, stop=stop, errors=self._errors)
        if not self._slot.acquire(timeout=budget.remaining()):
            raise _timeout()
        submitted = False
        try:
            wait = budget.remaining()
            if self._worker is None:
                self._worker = Thread(target=self._loop, name="eltdx-market-request", daemon=True)
                self._worker.start()
            done: Future[T] = Future()
            self._queue.put((budget, logger.wrap(operation), done))
            submitted = True
        finally:
            if not submitted:
                self._slot.release()
        try:
            value = done.result(timeout=wait)
        except TimeoutError:
            raise _timeout() from None
        budget.remaining()
        return value
