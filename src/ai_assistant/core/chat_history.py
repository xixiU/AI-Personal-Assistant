"""
用户提问历史持久化

从 2026-12 版本起仅写入数据库，不再写入 JSONL 文件。
历史 JSONL 文件仍可读取，用于数据迁移和历史查询。
"""

import json
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, List, Dict
from loguru import logger


class ChatHistoryManager:
    """用户提问历史持久化管理（从 2026-12 版本起仅写数据库；读取兼容历史 JSONL）"""

    def __init__(self, history_dir: str = "./data/chat_history", db_manager=None):
        self.history_dir = Path(history_dir)
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self.db_manager = db_manager  # 数据库管理器（可选）
        self._lock = threading.Lock()
        logger.info(f"对话历史管理器初始化: {self.history_dir}, 数据库: {'启用' if db_manager else '未启用'}")

    def save(
        self,
        session_id: str,
        query: str,
        answer: str,
        latency_ms: Optional[int] = None,
        source: str = "unknown",
        metadata: Optional[dict] = None,
        context_key: str = "",
        chain_info: Optional[dict] = None,
        user_id: Optional[str] = None,
        user_name: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> str:
        """
        保存一条对话记录

        Args:
            session_id: 会话 ID（飞书 chat_id / web session / 微信窗口名），归档/聚合维度
            query: 用户提问
            answer: AI 回复
            latency_ms: 响应耗时（毫秒）
            source: 提问来源（"feishu", "wechat", "web"）
            metadata: 附加元数据（如 mode、tool_rounds、doc_count 等）
            context_key: 引用链标识（飞书 root_id 或首条 message_id），用于按引用链
                重建完整历史。同一条引用链的所有轮共享同一 context_key。
            chain_info: 引用链排查字段（message_id / parent_id / root_id），仅用于
                核对飞书 root_id 行为，不参与检索。
            user_id: 用户标识（飞书 open_id、web session user 等），用于核对操作者
            user_name: 用户昵称（飞书通讯录姓名等），用于核对操作者
            message_id: AI 回复的消息 ID（飞书场景传 AI 回复的 message_id，用于反馈
                按钮点击时精确查找 record_id；其他来源不传）

        Returns:
            record_id: 本条记录的唯一标识
        """
        record_id = str(uuid.uuid4())
        record = {
            "record_id": record_id,
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "session_id": session_id,
            "source": source,
            "query": query,
            "answer": answer,
            "latency_ms": latency_ms,
        }

        # 用户信息（飞书场景通过通讯录 API 获取，获取失败或其他来源时为空）
        if user_id:
            record["user_id"] = user_id
        if user_name:
            record["user_name"] = user_name

        # 引用链标识（路径 B：按引用链重建完整历史的检索键）
        if context_key:
            record["context_key"] = context_key
        # 引用链排查字段（便于核对飞书 root_id 行为）
        if chain_info:
            record["chain_info"] = chain_info

        # 消息 ID（飞书场景的 AI 回复消息 ID，用于反馈按钮精确查找 record_id）
        if message_id:
            record["message_id"] = message_id

        # 添加 metadata（如果有）
        if metadata:
            record["metadata"] = metadata

        # 从 2026-12 版本起仅写数据库，不再写入 JSONL 文件

        # 写数据库（失败不影响主流程）
        if self.db_manager and user_id:
            try:
                from ai_assistant.models import ChatHistoryDB

                # 创建数据库记录
                db_record = ChatHistoryDB.from_jsonl_record(record)

                # 覆盖 user_id 为 UUID
                db_record.user_id = user_id  # 使用传入的 user_id（UUID）

                # 写入数据库
                with self.db_manager.get_session() as session:
                    session.add(db_record)
                    session.commit()

                logger.debug(f"数据库写入成功: record_id={record_id}, user_id={user_id[:8]}...")
            except Exception as e:
                # 数据库写入失败不阻塞流程，记录错误日志
                logger.error(f"数据库写入失败: record_id={record_id}, error={e}", exc_info=True)

        return record_id

    def get_record_by_id(self, record_id: str) -> Optional[dict]:
        """
        根据 record_id 查询对话记录

        优先从数据库查询（2026-12 版本起数据仅写数据库），
        数据库未命中或未启用时降级查询历史 JSONL 文件。

        Args:
            record_id: 记录唯一标识

        Returns:
            找到的记录字典，未找到返回 None
        """
        if not record_id:
            return None

        # 1. 优先从数据库查询（2026-12 版本起数据仅写数据库）
        if self.db_manager:
            try:
                from ai_assistant.models.chat_history_db import ChatHistoryDB
                with self.db_manager.get_session() as session:
                    db_record = session.query(ChatHistoryDB).filter(
                        ChatHistoryDB.record_id == record_id
                    ).first()
                    if db_record:
                        return db_record.to_dict()
            except Exception as e:
                logger.warning(f"数据库查询记录失败，降级读取 JSONL: record_id={record_id}, error={e}")

        # 2. 降级：从历史 JSONL 文件读取（兼容历史数据）
        with self._lock:
            # 从今天往前遍历最多 7 天
            for days_ago in range(7):
                date = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
                file_path = self.history_dir / f"{date}.jsonl"

                if not file_path.exists():
                    continue

                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        for line in f:
                            try:
                                record = json.loads(line.strip())
                                if record.get("record_id") == record_id:
                                    return record
                            except json.JSONDecodeError:
                                # 跳过损坏的行
                                continue
                except Exception as e:
                    logger.warning(f"读取历史文件 {file_path} 失败: {e}")
                    continue

        return None

    def get_records_by_ids(self, record_ids: List[str]) -> Dict[str, dict]:
        """
        批量查询对话记录

        优先从数据库查询（2026-12 版本起数据仅写数据库），
        数据库中未命中的 ID 再降级查询历史 JSONL 文件（兼容历史数据）。

        Args:
            record_ids: 记录 ID 列表

        Returns:
            {record_id: record} 字典，未找到的 ID 不在结果中
        """
        if not record_ids:
            return {}

        result: Dict[str, dict] = {}
        remaining_ids = set(record_ids)

        # 1. 优先从数据库查询（2026-12 版本起数据仅写数据库）
        if self.db_manager:
            try:
                from ai_assistant.models.chat_history_db import ChatHistoryDB
                with self.db_manager.get_session() as session:
                    db_records = session.query(ChatHistoryDB).filter(
                        ChatHistoryDB.record_id.in_(list(remaining_ids))
                    ).all()
                    for db_record in db_records:
                        result[db_record.record_id] = db_record.to_dict()
                        remaining_ids.discard(db_record.record_id)
                    if db_records:
                        logger.debug(
                            f"数据库批量查询记录: 命中 {len(db_records)} 条，剩余 {len(remaining_ids)} 条"
                        )
            except Exception as e:
                logger.warning(f"数据库批量查询记录失败，降级读取 JSONL: error={e}")

        # 全部命中则无需扫描 JSONL
        if not remaining_ids:
            return result

        # 2. 降级：从历史 JSONL 文件读取（兼容历史数据）
        with self._lock:
            # 从今天往前遍历最多 7 天
            for days_ago in range(7):
                if not remaining_ids:
                    break

                date = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
                file_path = self.history_dir / f"{date}.jsonl"

                if not file_path.exists():
                    continue

                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        for line in f:
                            try:
                                record = json.loads(line.strip())
                                rid = record.get("record_id")
                                if rid and rid in remaining_ids:
                                    result[rid] = record
                                    remaining_ids.remove(rid)
                            except json.JSONDecodeError:
                                # 跳过损坏的行
                                continue
                except Exception as e:
                    logger.warning(f"读取历史文件 {file_path} 失败: {e}")
                    continue

        return result

    def get_records_by_context_key(
        self, context_key: str, days: int = 7, max_records: int = 50
    ) -> List[dict]:
        """
        按引用链标识 context_key 捞出该链的全部对话记录（路径 B 的核心）。

        用于"用户引用某条消息追问"时，从持久化历史里重建整条引用链的完整问答，
        不受内存上下文窗口(max_messages)、会话过期(session_timeout)、进程重启影响。

        优先从数据库查询（2026-12 版本起数据仅写数据库），
        数据库未命中或未启用时降级查询历史 JSONL 文件。

        Args:
            context_key: 引用链标识（飞书 root_id 或链首 message_id）
            days: 向前回溯的天数（默认 7 天，覆盖 jsonl 按天归档）
            max_records: 单链最多返回条数上限（防御异常长链，默认 50 轮）

        Returns:
            该链的记录列表，按 timestamp 升序（最早的问答在前）。未命中返回 []。
        """
        if not context_key:
            return []

        # 1. 优先从数据库查询（2026-12 版本起数据仅写数据库）
        if self.db_manager:
            try:
                from ai_assistant.models.chat_history_db import ChatHistoryDB
                cutoff = datetime.now() - timedelta(days=days)
                with self.db_manager.get_session() as session:
                    # 先按时间倒序取最近 max_records 条，再反转为升序（与 JSONL 逻辑一致：
                    # 保留最近 N 轮，返回最早在前）。timestamp 精度仅到秒，同秒记录用
                    # created_at（微秒精度）做次级排序，保证插入顺序稳定。
                    db_records = session.query(ChatHistoryDB).filter(
                        ChatHistoryDB.context_key == context_key,
                        ChatHistoryDB.timestamp >= cutoff,
                    ).order_by(
                        ChatHistoryDB.timestamp.desc(),
                        ChatHistoryDB.created_at.desc(),
                    ).limit(max_records).all()
                    if db_records:
                        matched = [r.to_dict() for r in reversed(db_records)]
                        logger.debug(
                            f"数据库查询引用链 context_key={context_key}: 找到 {len(matched)} 条记录"
                        )
                        return matched
            except Exception as e:
                logger.warning(f"数据库查询引用链失败，降级读取 JSONL: context_key={context_key}, error={e}")

        # 2. 降级：从历史 JSONL 文件读取（兼容历史数据）
        matched: List[dict] = []
        with self._lock:
            # 从今天往前遍历；同一条链可能跨天，需合并多个 jsonl
            for days_ago in range(days):
                date = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
                file_path = self.history_dir / f"{date}.jsonl"

                if not file_path.exists():
                    continue

                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        for line in f:
                            try:
                                record = json.loads(line.strip())
                                if record.get("context_key") == context_key:
                                    matched.append(record)
                            except json.JSONDecodeError:
                                continue
                except Exception as e:
                    logger.warning(f"读取历史文件 {file_path} 失败: {e}")
                    continue

        # 按 timestamp 升序（最早在前）；timestamp 缺失的排最后
        matched.sort(key=lambda r: r.get("timestamp", "9999"))

        # 防御异常长链：只保留最近 max_records 轮
        if len(matched) > max_records:
            matched = matched[-max_records:]

        return matched

    def find_record_by_query(
        self, session_id: str, query: str, source: str = "feishu", days: int = 7, max_scan: int = 1000
    ) -> Optional[str]:
        """
        根据 session_id、query 和 source 查找 record_id（用于缓存未命中时的反馈容错）

        优先从数据库查询（2026-12 版本起数据仅写数据库），
        数据库未命中或未启用时降级从 JSONL 文件倒序读取（最新消息优先）。

        Args:
            session_id: 会话 ID（飞书群 chat_id）
            query: 用户提问文本（需与保存时的 query 完全一致，strip 后精确匹配）
            source: 来源（默认 "feishu"）
            days: 向前回溯的天数（默认 7 天）
            max_scan: 最多扫描条数（默认 1000 条，避免全文件扫描）

        Returns:
            找到返回 record_id，否则返回 None
        """
        if not query:
            return None

        query_normalized = query.strip()
        if not query_normalized:
            return None

        # 1. 优先从数据库查询（2026-12 版本起数据仅写数据库）
        if self.db_manager:
            try:
                from ai_assistant.models.chat_history_db import ChatHistoryDB
                from datetime import timedelta as _td
                cutoff = datetime.now() - _td(days=days)
                with self.db_manager.get_session() as session:
                    # 先精确匹配（strip 后相等），数据库用 trim 比较
                    db_record = session.query(ChatHistoryDB).filter(
                        ChatHistoryDB.session_id == session_id,
                        ChatHistoryDB.source == source,
                        ChatHistoryDB.query == query_normalized,
                        ChatHistoryDB.timestamp >= cutoff,
                    ).order_by(ChatHistoryDB.timestamp.desc()).first()
                    if db_record:
                        logger.info(
                            f"✅ 数据库查找到 record_id={db_record.record_id} (query 匹配)"
                        )
                        return db_record.record_id
            except Exception as e:
                logger.warning(f"数据库按 query 查询失败，降级读取 JSONL: error={e}")

        # 2. 降级：从历史 JSONL 文件读取（兼容历史数据）
        scanned = 0
        with self._lock:
            # 从今天往前遍历
            for days_ago in range(days):
                if scanned >= max_scan:
                    break

                date = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
                file_path = self.history_dir / f"{date}.jsonl"

                if not file_path.exists():
                    continue

                try:
                    # 读取整个文件并倒序处理（最新消息优先）
                    with open(file_path, "r", encoding="utf-8") as f:
                        lines = f.readlines()

                    # 倒序遍历
                    for line in reversed(lines):
                        if scanned >= max_scan:
                            break

                        scanned += 1
                        try:
                            record = json.loads(line.strip())
                            # 匹配条件：session_id + source + query
                            if (
                                record.get("session_id") == session_id
                                and record.get("source") == source
                                and record.get("query", "").strip() == query_normalized
                            ):
                                return record.get("record_id")
                        except json.JSONDecodeError:
                            # 跳过损坏的行
                            continue
                except Exception as e:
                    logger.warning(f"读取历史文件 {file_path} 失败: {e}")
                    continue

        return None

    def find_record_by_message_id(
        self, message_id: str, source: str = "feishu", days: int = 7, max_scan: int = 500
    ) -> Optional[str]:
        """
        根据 message_id 精确查找 record_id（飞书反馈按钮专用）

        优先从数据库查询（2026-12 版本起数据仅写数据库），
        数据库未命中或未启用时降级从 JSONL 文件倒序读取（最新消息优先）。

        Args:
            message_id: 飞书消息 ID（AI 回复的消息 ID）
            source: 来源（默认 "feishu"）
            days: 向前回溯的天数（默认 7 天）
            max_scan: 最多扫描条数（默认 500 条，message_id 重复概率极低）

        Returns:
            找到返回 record_id，否则返回 None
        """
        if not message_id:
            return None

        # 1. 优先从数据库查询（2026-12 版本起数据仅写数据库）
        if self.db_manager:
            try:
                from ai_assistant.models.chat_history_db import ChatHistoryDB
                with self.db_manager.get_session() as session:
                    db_record = session.query(ChatHistoryDB).filter(
                        ChatHistoryDB.message_id == message_id,
                        ChatHistoryDB.source == source,
                    ).order_by(ChatHistoryDB.timestamp.desc()).first()
                    if db_record:
                        logger.info(
                            f"✅ 数据库查找到 record_id={db_record.record_id} "
                            f"(message_id={message_id})"
                        )
                        return db_record.record_id
            except Exception as e:
                logger.warning(f"数据库按 message_id 查询失败，降级读取 JSONL: error={e}")

        # 2. 降级：从历史 JSONL 文件读取（兼容历史数据）
        scanned = 0
        with self._lock:
            # 从今天往前遍历
            for days_ago in range(days):
                if scanned >= max_scan:
                    break

                date = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
                file_path = self.history_dir / f"{date}.jsonl"

                if not file_path.exists():
                    continue

                try:
                    # 读取整个文件并倒序处理（最新消息优先）
                    with open(file_path, "r", encoding="utf-8") as f:
                        lines = f.readlines()

                    # 倒序遍历
                    for line in reversed(lines):
                        if scanned >= max_scan:
                            break

                        scanned += 1
                        try:
                            record = json.loads(line.strip())
                            # 匹配条件：message_id + source（精确匹配）
                            if (
                                record.get("message_id") == message_id
                                and record.get("source") == source
                            ):
                                return record.get("record_id")
                        except json.JSONDecodeError:
                            # 跳过损坏的行
                            continue
                except Exception as e:
                    logger.warning(f"读取历史文件 {file_path} 失败: {e}")
                    continue

        return None


    def update_message_id(self, record_id: str, message_id: str, days: int = 7) -> bool:
        """
        更新已保存记录的 message_id（飞书场景专用）

        用于飞书场景：AI 回复生成并保存历史后，发送消息成功才能拿到 message_id，
        需要追加更新到已保存的历史记录中。

        优先更新数据库（2026-12 版本起数据仅写数据库），
        数据库未命中或未启用时降级更新历史 JSONL 文件。

        Args:
            record_id: 记录唯一标识
            message_id: 飞书消息 ID（AI 回复的 message_id）
            days: 向前回溯的天数（默认 7 天）

        Returns:
            更新成功返回 True，未找到记录返回 False
        """
        if not record_id or not message_id:
            return False

        # 1. 优先更新数据库（2026-12 版本起数据仅写数据库）
        if self.db_manager:
            try:
                from ai_assistant.models.chat_history_db import ChatHistoryDB
                with self.db_manager.get_session() as session:
                    db_record = session.query(ChatHistoryDB).filter(
                        ChatHistoryDB.record_id == record_id
                    ).first()
                    if db_record:
                        db_record.message_id = message_id
                        session.commit()
                        logger.debug(f"更新数据库 record_id={record_id} 的 message_id={message_id}")
                        return True
            except Exception as e:
                logger.warning(f"数据库更新 message_id 失败，降级更新 JSONL: error={e}")

        # 2. 降级：更新历史 JSONL 文件（兼容历史数据）
        with self._lock:
            # 从今天往前遍历最多 days 天
            for days_ago in range(days):
                date = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")
                file_path = self.history_dir / f"{date}.jsonl"

                if not file_path.exists():
                    continue

                try:
                    # 读取所有行
                    with open(file_path, "r", encoding="utf-8") as f:
                        lines = f.readlines()

                    # 查找并更新目标记录
                    updated = False
                    for i, line in enumerate(lines):
                        try:
                            record = json.loads(line.strip())
                            if record.get("record_id") == record_id:
                                # 找到目标记录，添加 message_id
                                record["message_id"] = message_id
                                lines[i] = json.dumps(record, ensure_ascii=False) + "\n"
                                updated = True
                                break
                        except json.JSONDecodeError:
                            # 跳过损坏的行
                            continue

                    # 如果找到并更新了，写回文件
                    if updated:
                        with open(file_path, "w", encoding="utf-8") as f:
                            f.writelines(lines)
                        logger.debug(f"更新 record_id={record_id} 的 message_id={message_id}")
                        return True

                except Exception as e:
                    logger.warning(f"更新历史文件 {file_path} 失败: {e}")
                    continue

        return False
