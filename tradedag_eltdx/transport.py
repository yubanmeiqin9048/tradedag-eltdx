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

_REQUEST_TIMEOUT = 4.0
_POOL_SIZE = 4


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


class Budget:
    """
    单次读取共享的单调截止计时器；排队、分页与最多一次网络重试均计入同一预算。
    """

    def __init__(
        self,
        clock: Clock,
        deadline: datetime,
        seconds: float | None = None,
        *,
        stop: StopSignal | None = None,
        errors: EltdxErrorTypes | None = None,
    ) -> None:
        self.clock = clock
        left = (deadline - clock.now()).total_seconds()
        if seconds is not None:
            left = min(left, seconds)
        self._end = clock.monotonic() + left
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
                if attempt:
                    logger.exception("eltdx.transport_failed", plugin_id="eltdx", attempt=attempt + 1)
                    if isinstance(exc, self._errors.timeout_errors):
                        raise _timeout() from None
                    raise Rejected(Problem("read_failed", "上游数据读取失败。")) from None
        raise AssertionError


def native_client(server: str) -> Any:
    """
    惰性导入 `eltdx` 并创建基于上游原生连接池的同步客户端；不探测主机、不启动心跳，保持原生协议服务路径。

    :param server: 可选 `主机:端口`；空字符串表示使用上游默认主机列表。
    :return: 配置完成的 `eltdx.TdxClient` 实例。
    :raises ImportError: 运行环境未安装 `eltdx` 时抛出。
    """
    eltdx_mod = importlib.import_module("eltdx")
    transport_mod = importlib.import_module("eltdx.transport")
    hosts = [server] if server else None
    pool = transport_mod.PooledSocketTransport(
        hosts=hosts,
        timeout=_REQUEST_TIMEOUT,
        pool_size=_POOL_SIZE,
        probe_hosts=False,
        heartbeat_interval=None,
    )
    try:
        return eltdx_mod.TdxClient(
            transport=pool,
            timeout=_REQUEST_TIMEOUT,
            pool_size=_POOL_SIZE,
            probe_hosts=False,
            heartbeat_interval=None,
        )
    except BaseException:
        pool.close()
        raise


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
        seconds: float | None = None,
        stop: StopSignal | None = None,
    ) -> T:
        """
        按单调预算占用请求槽执行一次完整读取；调用方停止等待后迟到返回值不交付。

        :param deadline: 本次调用的绝对截止时点。
        :param operation: 接收 `Budget` 并执行读取的闭包。
        :param seconds: 可选单次读取上限秒数；不传时预算完全跟随调用方 `deadline`。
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
