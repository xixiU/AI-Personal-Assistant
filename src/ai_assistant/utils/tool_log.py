"""
工具调用日志（Anthropic agentic 串行/并行、运维模式、OpenAI 日志工具循环四处共用）

格式固定，便于 grep 关联：request_id(trace_id) → call_id → tool_use_id
  开始: 工具调用开始: request_id=R, call_id=C, tool=NAME, tool_use_id=ID
  结束: 工具调用结束: request_id=R, call_id=C, tool=NAME, tool_use_id=ID, status=ok|error|timeout, result_chars=N, elapsed_ms=M[, error=Type]

防回归：
1. 只记工具名、短 id、规模、耗时，不记参数和结果正文（含用户案号等）；
2. status 不看结果里有没有 "error" 键：正常结果可能本来就带 error 字段。
   判定依据只有：是否抛异常、是否超时、工具返回的明确失败标志（success is False）
   或调用方显式传入 failed=True；
3. 线程池中调用前必须 contextvars.copy_context().run，否则 request_id/call_id 为 "-"。
"""

from typing import Any, Optional

from loguru import logger

from ai_assistant.core.trace_context import get_call_id, get_trace_id
from ai_assistant.utils.log_summary import short_id

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_TIMEOUT = "timeout"


def _prefix(tool_name: str, tool_use_id: Any) -> str:
    return (
        f"request_id={get_trace_id()}, call_id={get_call_id()}, "
        f"tool={tool_name}, tool_use_id={short_id(tool_use_id)}"
    )


def tool_status(result: Any = None, *, exc: Optional[BaseException] = None,
                timed_out: bool = False, failed: bool = False) -> str:
    """按异常 / 超时 / 明确失败标志判定 status（不看 "error" 键）"""
    if timed_out:
        return STATUS_TIMEOUT
    if exc is not None:
        import concurrent.futures
        if isinstance(exc, (TimeoutError, concurrent.futures.TimeoutError)):
            return STATUS_TIMEOUT
        return STATUS_ERROR
    if failed:
        return STATUS_ERROR
    if isinstance(result, dict) and result.get("success") is False:
        return STATUS_ERROR
    return STATUS_OK


def log_tool_start(tool_name: str, tool_use_id: Any) -> None:
    logger.info(f"工具调用开始: {_prefix(tool_name, tool_use_id)}")


def log_tool_end(tool_name: str, tool_use_id: Any, status: str, elapsed_ms: int,
                 result_chars: int = 0, exc: Optional[BaseException] = None) -> None:
    msg = (
        f"工具调用结束: {_prefix(tool_name, tool_use_id)}, status={status}, "
        f"result_chars={result_chars}, elapsed_ms={elapsed_ms}"
    )
    if exc is not None:
        # 只记异常类型，异常文本可能带路径/参数
        msg += f", error={type(exc).__name__}"
    (logger.info if status == STATUS_OK else logger.warning)(msg)
