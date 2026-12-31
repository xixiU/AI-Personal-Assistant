"""
轻量级并发执行工具：进程级线程池 + contextvars 透传。

用途：把主流程与文档检索中互相独立、可能耗时的前置操作并行执行——
- 主流程前置：引用链历史重建（DB 查询）、用户信息获取（飞书 API）、进度卡片发送（飞书 API）
- 文档检索：本地关键词直查（文件扫描）与索引加载 / 混合检索并行

⚠️ 必须使用独立线程池，不能提交到 main.py 的事件处理池（event-worker）或
AIProvider 的 precall 池：那些池中的线程正在同步等待这里的结果，若把任务
提交到同一个池，线程被占满后会互相等待 → 线程饥饿死锁。本池任务内部不得
再向本池提交并等待（同理会饥饿），池满时只会排队变慢，不会死锁。

任务统一通过 contextvars.copy_context().run 提交：trace_id 存在 ContextVar 里，
线程池不会自动继承，漏掉会让子线程日志 trace_id 变成 "-"，无法按请求串联排查。
每个任务必须各自 copy 一份 Context（同一个 Context 不能被多个线程同时 run）。
"""
import contextvars
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Optional, TypeVar

from loguru import logger

_T = TypeVar("_T")

# 主流程前置任务池默认大小：默认并发 5 个请求 × 最多 3 路前置任务 = 15
# 配置项 system.prep_max_workers 可覆盖（<=0 或非法时回落默认值）
_DEFAULT_PREP_WORKERS = 16
# 文档检索并行任务池默认大小：每个请求最多 submit 1~2 个任务（grep / 索引加载）
_DEFAULT_SEARCH_WORKERS = 8

_prep_executor: Optional[ThreadPoolExecutor] = None
_prep_lock = threading.Lock()
_prep_max_workers = _DEFAULT_PREP_WORKERS

_search_executor: Optional[ThreadPoolExecutor] = None
_search_lock = threading.Lock()
_search_max_workers = _DEFAULT_SEARCH_WORKERS


def _parse_workers(raw: Any, default: int, name: str) -> int:
    """解析并发池大小：非法/<=0 回落默认值"""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning(f"{name} 配置非法，使用默认值 {default}: {raw!r}")
        return default
    if value <= 0:
        logger.warning(f"{name} 配置非法（<=0），使用默认值 {default}: {raw!r}")
        return default
    return value


def configure_prep_executor(max_workers: Any = None) -> int:
    """
    配置主流程前置任务池大小（进程级，启动时调用；池创建后修改不生效）。

    Returns:
        最终生效的最大线程数
    """
    global _prep_max_workers
    if max_workers is not None:
        _prep_max_workers = _parse_workers(
            max_workers, _DEFAULT_PREP_WORKERS, "system.prep_max_workers"
        )
    return _prep_max_workers


def configure_search_executor(max_workers: Any = None) -> int:
    """
    配置文档检索并行任务池大小（进程级，启动时调用；池创建后修改不生效）。

    Returns:
        最终生效的最大线程数
    """
    global _search_max_workers
    if max_workers is not None:
        _search_max_workers = _parse_workers(
            max_workers, _DEFAULT_SEARCH_WORKERS, "feishu_docs.search_parallel_max_workers"
        )
    return _search_max_workers


def _get_prep_executor() -> ThreadPoolExecutor:
    """懒加载主流程前置任务池（进程级单例，线程安全）。"""
    global _prep_executor
    if _prep_executor is None:
        with _prep_lock:
            if _prep_executor is None:
                _prep_executor = ThreadPoolExecutor(
                    max_workers=_prep_max_workers,
                    thread_name_prefix="prep-parallel",
                )
    return _prep_executor


def _get_search_executor() -> ThreadPoolExecutor:
    """懒加载文档检索并行任务池（进程级单例，线程安全）。"""
    global _search_executor
    if _search_executor is None:
        with _search_lock:
            if _search_executor is None:
                _search_executor = ThreadPoolExecutor(
                    max_workers=_search_max_workers,
                    thread_name_prefix="doc-search-parallel",
                )
    return _search_executor


def submit_prep_task(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> "Future[_T]":
    """
    提交主流程前置任务到独立池，并继承当前线程的 contextvars（trace_id）。

    Args:
        fn: 要执行的函数
        *args: 位置参数
        **kwargs: 关键字参数

    Returns:
        Future
    """
    ctx = contextvars.copy_context()
    return _get_prep_executor().submit(ctx.run, fn, *args, **kwargs)


def submit_search_task(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> "Future[_T]":
    """
    提交文档检索并行任务到独立池，并继承当前线程的 contextvars（trace_id）。

    Args:
        fn: 要执行的函数
        *args: 位置参数
        **kwargs: 关键字参数

    Returns:
        Future
    """
    ctx = contextvars.copy_context()
    return _get_search_executor().submit(ctx.run, fn, *args, **kwargs)


def shutdown_parallel_executors(wait: bool = False) -> None:
    """关闭两个池（进程退出时可选调用）"""
    global _prep_executor, _search_executor
    with _prep_lock:
        if _prep_executor is not None:
            _prep_executor.shutdown(wait=wait)
            _prep_executor = None
    with _search_lock:
        if _search_executor is not None:
            _search_executor.shutdown(wait=wait)
            _search_executor = None
