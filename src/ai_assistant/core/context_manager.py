from datetime import datetime
from typing import Dict, List, Optional
import threading
from ai_assistant.core.models import Message, Session


class ContextManager:
    """上下文管理器，管理多个会话的消息历史（线程安全）"""

    def __init__(self, max_messages: int = 10, session_timeout: int = 3600):
        """
        初始化上下文管理器

        Args:
            max_messages: 每个会话保留的最大消息数
            session_timeout: 会话超时时间（秒）
        """
        self.max_messages = max_messages
        self.session_timeout = session_timeout
        self.sessions: Dict[str, Session] = {}
        self.lock = threading.RLock()  # 可重入锁，支持嵌套调用

    def get_or_create_session(self, session_id: str) -> Session:
        """获取或创建会话（线程安全）"""
        with self.lock:
            if session_id not in self.sessions:
                self.sessions[session_id] = Session(
                    session_id=session_id,
                    messages=[],
                    max_messages=self.max_messages
                )
            return self.sessions[session_id]

    def add_message(self, session_id: str, message: Message) -> None:
        """向会话添加消息（线程安全）"""
        with self.lock:
            session = self.get_or_create_session(session_id)
            session.add_message(message)

    def replace_last_message(
        self,
        session_id: str,
        message: Message,
        expected_last: Optional[Message] = None,
    ) -> bool:
        """
        替换会话中的最后一条消息（线程安全）。

        用于 Web 同 session 重发：上一轮失败未写 assistant 时，上下文末尾会残留一条
        未回复的 user 消息；若直接追加会形成相邻 user（provider 要求角色交替），
        由调用方先合并两条 user 内容再调用本方法替换末尾那条。

        Args:
            session_id: 会话/上下文标识
            message: 用于替换末尾消息的新消息
            expected_last: 可选乐观锁；提供时仅当当前末条仍是该消息对象才替换，
                避免并发下把另一请求刚追加的 assistant 误替换掉

        Returns:
            True 表示替换成功；会话不存在/为空或末条已不是 expected_last 时返回 False
            （调用方应回退到 add_message）
        """
        with self.lock:
            session = self.sessions.get(session_id)
            if session is None or not session.messages:
                return False
            if expected_last is not None and session.messages[-1] is not expected_last:
                return False
            session.messages[-1] = message
            session.last_active = datetime.now()
            return True

    def get_context(self, session_id: str) -> List[Message]:
        """获取会话的上下文消息（线程安全）"""
        with self.lock:
            session = self.get_or_create_session(session_id)
            return session.get_context_messages()

    def clear_context(self, session_id: str) -> None:
        """
        清空指定会话的上下文消息（线程安全）

        用于消息编辑重答场景：编辑的是同一条消息、context_key 不变，
        若不清空则"改错前的问题 + 上次错答案 + 改对后的问题"会一起送给 AI。

        只清消息、保留 Session 对象本身（避免并发下另一线程持有旧引用后写入丢失）。

        Args:
            session_id: 会话/上下文标识
        """
        with self.lock:
            session = self.sessions.get(session_id)
            if session is not None:
                session.messages.clear()

    def cleanup_expired_sessions(self) -> None:
        """清理过期的会话（线程安全）"""
        now = datetime.now()
        expired_sessions = []

        with self.lock:
            for session_id, session in self.sessions.items():
                if (now - session.last_active).total_seconds() > self.session_timeout:
                    expired_sessions.append(session_id)

            for session_id in expired_sessions:
                del self.sessions[session_id]
