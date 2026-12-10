"""
Progress Context - 请求级进度回调上下文

用 contextvars 在 call -> _send_with_context -> 工具循环 之间传递进度回调，
避免修改 _send_with_context 抽象签名（所有子类无需改动）。

注意：
- provider 是单例、被线程池并发调用，回调绝不能挂在 self 上（与 log_tools 同理）。
- 工具循环与 call 在同一线程同步执行，set/get 处于同一上下文；
  precall 线程池不会继承该上下文，也不需要继承。
- 回调异常一律吞掉只记日志，进度更新失败不得影响主回答。
"""
import logging
from contextvars import ContextVar, Token
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# 回调签名：callback(stage: str, detail: str) -> None
ProgressCallback = Callable[[str, str], None]

_progress_cb_var: ContextVar[Optional[ProgressCallback]] = ContextVar("progress_callback", default=None)


def set_progress_callback(callback: Optional[ProgressCallback]) -> Token:
    """设置当前上下文的进度回调，返回 token 供 reset 使用"""
    return _progress_cb_var.set(callback)


def reset_progress_callback(token: Token) -> None:
    """恢复设置前的回调（必须在 finally 中调用，防止线程复用时串到下一个请求）"""
    try:
        _progress_cb_var.reset(token)
    except Exception as e:  # token 跨上下文等异常情况
        logger.debug(f"重置进度回调失败: {e}")
        _progress_cb_var.set(None)


def report_progress(stage: str, detail: str = "") -> None:
    """上报进度；无回调时为空操作，回调异常不外抛"""
    callback = _progress_cb_var.get()
    if callback is None:
        return
    try:
        callback(stage, detail)
    except Exception as e:
        logger.warning(f"进度回调执行失败（不影响回复）: {e}")
