"""
用户近期历史关联模块

在关键词提取阶段查询用户最近 N 分钟的提问与回答，
送给大模型判断本次提问是否与历史相关，相关时注入历史上下文。
"""

from datetime import datetime, timedelta
from typing import List, Dict, Optional, Tuple
from loguru import logger

from ai_assistant.core.chat_history_db import ChatHistoryDBQuery
from ai_assistant.utils.log_summary import summarize_text


class RecentHistoryRelevance:
    """用户近期历史关联器"""

    def __init__(
        self,
        db_query: Optional[ChatHistoryDBQuery],
        enabled: bool = True,
        time_window_minutes: int = 30,
        max_candidates: int = 10,
        max_inject_chars: int = 2000,
    ):
        """
        初始化近期历史关联器

        Args:
            db_query: 数据库查询实例（可选，未传时功能降级为禁用）
            enabled: 是否启用（配置开关）
            time_window_minutes: 时间窗口（分钟）
            max_candidates: 最多查询的候选条数
            max_inject_chars: 注入历史的总字符数上限
        """
        self.db_query = db_query
        self.enabled = enabled and (db_query is not None)
        self.time_window_minutes = time_window_minutes
        self.max_candidates = max_candidates
        self.max_inject_chars = max_inject_chars

        if self.enabled:
            logger.info(
                f"近期历史关联已启用: time_window={time_window_minutes}分钟, "
                f"max_candidates={max_candidates}条, max_inject_chars={max_inject_chars}"
            )
        else:
            reason = "未注入 db_query" if db_query is None else "配置禁用"
            logger.info(f"近期历史关联已禁用: {reason}")

    def get_recent_candidates(
        self,
        user_id: str,
        session_id: Optional[str],
        source: str,
        current_message_id: Optional[str] = None,
        exclude_context_key: Optional[str] = None,
    ) -> List[Dict]:
        """
        查询用户最近 N 分钟的提问与回答（候选历史）

        范围：
        - 飞书：同一用户 + 同一会话（chat_id）。用户私聊里问过的内容不能被注入到
          群聊回答里，群里其他人会看到。
        - web：只按同一用户。web 是个人登录页面，没有旁观者；前端新开会话会换
          session_id，按会话过滤会让功能失效。

        Args:
            user_id: 用户标识（飞书 open_id、web 登录用户等）
            session_id: 会话 ID（飞书 chat_id；web 不参与过滤）
            source: 来源（feishu / web）
            current_message_id: 当前消息的 message_id（需排除，避免自己出现在候选里）
            exclude_context_key: 已经通过引用链重建的 context_key（需去重）

        Returns:
            候选历史列表，每项包含 record_id, query, answer, timestamp 等字段
            失败时返回空列表（fail-open）
        """
        if not self.enabled:
            return []

        # web 只按用户过滤；其余来源（飞书）必须带会话，防止私聊内容进群
        filter_session_id: Optional[str] = None if source == "web" else session_id
        if not user_id or (source != "web" and not session_id):
            logger.debug("user_id 或 session_id 为空，跳过近期历史查询")
            return []

        try:
            # 时间窗口：最近 N 分钟（库里 timestamp 是本地时间的 naive datetime，与 now() 一致）
            end_time = datetime.now()
            start_time = end_time - timedelta(minutes=self.time_window_minutes)

            records = self.db_query.query(
                user_id=user_id,
                session_id=filter_session_id,
                source=source,
                start_time=start_time.isoformat(),
                end_time=end_time.isoformat(),
                limit=self.max_candidates,
                offset=0,
            )

            # 过滤：排除当前消息、排除已通过引用链重建的记录
            filtered = []
            for rec in records:
                # 排除当前消息本身（按 message_id）
                chain_info = rec.get("chain_info") or {}
                rec_msg_id = chain_info.get("message_id", "")
                if current_message_id and rec_msg_id == current_message_id:
                    continue

                # 排除已通过引用链重建的记录（按 context_key 去重）
                rec_context_key = rec.get("context_key", "")
                if exclude_context_key and rec_context_key == exclude_context_key:
                    continue

                filtered.append(rec)

            # 按时间升序（最早的在前），与引用链重建的顺序一致
            filtered.sort(key=lambda r: r.get("timestamp", ""))

            if filtered:
                logger.info(
                    f"查询到近期历史候选 {len(filtered)} 条 "
                    f"(user={summarize_text(user_id, label='user_id')}, "
                    f"session={summarize_text(session_id, label='session')}, "
                    f"time_window={self.time_window_minutes}分钟)"
                )
            else:
                logger.debug(
                    f"未查询到近期历史候选 "
                    f"(user={summarize_text(user_id, label='user_id')}, "
                    f"session={summarize_text(session_id, label='session')})"
                )

            return filtered

        except Exception as e:
            logger.warning(f"查询近期历史失败（fail-open）: {e}", exc_info=True)
            return []

    @staticmethod
    def format_candidates_for_prompt(candidates: List[Dict]) -> str:
        """
        格式化候选历史为提示词文本（带编号的摘要列表）

        每条包含：编号、时间、问题摘要、回答摘要
        截断长文本，避免占用过多 token

        Args:
            candidates: 候选历史列表

        Returns:
            格式化后的文本（无候选时返回空字符串）
        """
        if not candidates:
            return ""

        lines = []
        for i, rec in enumerate(candidates, 1):
            timestamp = rec.get("timestamp", "")
            if isinstance(timestamp, datetime):
                time_str = timestamp.strftime("%H:%M")
            elif isinstance(timestamp, str):
                try:
                    time_str = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).strftime("%H:%M")
                except Exception:
                    time_str = timestamp[:16] if len(timestamp) >= 16 else timestamp
            else:
                time_str = "未知时间"

            # 问题和回答都做截断（最多约 150 字符）
            query = rec.get("query", "").strip()
            answer = rec.get("answer", "").strip()

            # 普通截断：超长时截断并加省略号
            query_summary = query[:150] + ("..." if len(query) > 150 else "")
            answer_summary = answer[:150] + ("..." if len(answer) > 150 else "")

            lines.append(
                f"{i}. [{time_str}] 问：{query_summary}  答：{answer_summary}"
            )

        return "\n".join(lines)

    @staticmethod
    def parse_relevant_indices(text: str, max_index: int) -> List[int]:
        """
        从 AI 返回的 JSON 中解析相关历史的编号列表

        支持格式：
        - {"related_history": [1, 3, 5]}
        - {"related_history": "1,3,5"}
        - {"related_history": []}（无关）

        Args:
            text: AI 返回的 JSON 文本（可能包含前导散文）
            max_index: 最大有效编号（候选数量）

        Returns:
            相关历史的编号列表（从 1 开始），解析失败或无关返回空列表
        """
        if not text or max_index <= 0:
            return []

        import json
        from ai_assistant.core.ai_provider import extract_first_json_object

        try:
            # 提取第一个 JSON 对象（兼容网关前导散文）
            json_text = extract_first_json_object(text.strip())
            if not json_text:
                logger.debug(f"未找到 JSON 对象: {summarize_text(text, label='response')}")
                return []

            data = json.loads(json_text)
            # 兼容两种字段名：related_history（标准）和 related（判定子调用简写）
            related = data.get("related_history") or data.get("related")

            if related is None:
                # JSON 中没有相关字段，fail-open
                logger.debug("JSON 中缺少 related_history/related 字段（fail-open）")
                return []

            # 解析编号列表
            indices = []
            if isinstance(related, list):
                # [1, 3, 5]
                indices = [int(x) for x in related if isinstance(x, (int, float))]
            elif isinstance(related, str):
                # "1,3,5"
                parts = related.strip().split(",")
                for part in parts:
                    part = part.strip()
                    if part.isdigit():
                        indices.append(int(part))
            else:
                logger.debug(f"related_history 类型不支持: {type(related)}")
                return []

            # 过滤越界编号（fail-open，不拒绝整个结果）
            valid_indices = []
            for idx in indices:
                if 1 <= idx <= max_index:
                    valid_indices.append(idx)
                else:
                    logger.warning(f"编号越界: {idx}（有效范围 1-{max_index}）")

            return valid_indices

        except json.JSONDecodeError as e:
            logger.warning(f"解析相关历史 JSON 失败（fail-open）: {e}")
            return []
        except Exception as e:
            logger.warning(f"解析相关历史编号异常（fail-open）: {e}")
            return []

    @staticmethod
    def inject_relevant_history(
        candidates: List[Dict],
        relevant_indices: List[int],
        max_inject_chars: int = 2000,
    ) -> Tuple[List[Dict[str, str]], str]:
        """
        选出要注入的相关历史轮次（完整问题+回答）

        返回结构化列表而不是拼好的文本：回答通常是多段 markdown，拼成文本再按
        空行拆回去会把回答截成第一段。

        Args:
            candidates: 候选历史列表
            relevant_indices: 相关历史的编号列表（从 1 开始）
            max_inject_chars: 注入的总字符数上限（问题+回答）

        Returns:
            (轮次列表, 标注文本) 元组
            - 轮次列表：每项 {"time": "HH:MM", "query": 完整问题, "answer": 完整回答}，按时间升序
            - 标注文本：用于在回复里可见地告知用户关联了哪些历史
        """
        if not relevant_indices or not candidates:
            return [], ""

        turns: List[Dict[str, str]] = []
        label_parts = []
        total_chars = 0

        # 去重并按编号（即时间）升序，保证注入顺序与对话顺序一致
        for idx in sorted(set(relevant_indices)):
            if idx < 1 or idx > len(candidates):
                continue  # 越界保护（已在 parse 阶段处理，这里二次保险）

            rec = candidates[idx - 1]  # 编号从 1 开始，列表索引从 0 开始
            query = rec.get("query", "").strip()
            answer = rec.get("answer", "").strip()
            timestamp = rec.get("timestamp", "")

            # 格式化时间
            if isinstance(timestamp, datetime):
                time_str = timestamp.strftime("%H:%M")
            elif isinstance(timestamp, str):
                try:
                    time_str = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).strftime("%H:%M")
                except Exception:
                    time_str = timestamp[:16] if len(timestamp) >= 16 else timestamp
            else:
                time_str = "未知时间"

            if not query or not answer:
                continue

            # 检查长度限制
            turn_chars = len(query) + len(answer)
            if total_chars + turn_chars > max_inject_chars:
                logger.info(f"注入历史达到字符上限 {max_inject_chars}，停止追加")
                break

            turns.append({"time": time_str, "query": query, "answer": answer})
            # 标注只显示时间+问题摘要（普通截断，约 30 字符，换行压成空格）
            query_one_line = " ".join(query.split())
            query_short = query_one_line[:30] + ("..." if len(query_one_line) > 30 else "")
            label_parts.append(f"{time_str} {query_short}")
            total_chars += turn_chars

        return turns, "；".join(label_parts)
