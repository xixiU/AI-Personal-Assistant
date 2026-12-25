"""
知识库引用洞察统计查询

基于 chat_history.metadata 与 feedback 表，提供 6 项统计：
1. RAG 降级到代码排查（agentic/operations）的比例与原因分布
2. 检索到 0 篇文档的问题清单（知识库盲区）
3. RAG 与代码排查两种模式的点踩率对比（按 record_id + user_id 去重）
4. AI 调用失败原因分布（metadata.error）
5. 文档引用频次排行、从未被引用的文档（依赖 metadata.retrieved_docs）
6. 点踩关联到的文档（文档质量差信号）

时间范围按 chat_history.timestamp 过滤（与后台统计口径一致）。
"""

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func
from loguru import logger

from ai_assistant.core.database import DatabaseManager
from ai_assistant.models.chat_history_db import ChatHistoryDB
from ai_assistant.models.feedback_db import FeedbackDB


def _mode_of(metadata: Optional[Dict[str, Any]]) -> str:
    """取记录的实际执行模式，无 metadata 归为 unknown"""
    if not isinstance(metadata, dict):
        return "unknown"
    mode = metadata.get("mode")
    return str(mode) if mode else "unknown"


def _feedback_type_value(feedback_type: Any) -> str:
    """反馈类型统一为小写字符串（兼容 Enum 实例与原始字符串）"""
    value = getattr(feedback_type, "value", feedback_type)
    return str(value).lower() if value is not None else ""


def _doc_key(item: Dict[str, Any]) -> str:
    """文档唯一键：优先 token，缺失时退回标题"""
    token = str(item.get("token") or "")
    if token:
        return token
    title = str(item.get("title") or "")
    return f"title:{title}" if title else ""


def _fmt_time(value: Any) -> str:
    """时间统一成 YYYY-MM-DD HH:MM:SS 字符串"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value) if value else ""


class KBInsightsQuery:
    """知识库引用洞察查询类"""

    def __init__(self, db_manager: DatabaseManager):
        self.db_manager = db_manager

    # ------------------------------------------------------------------
    # 公共数据读取
    # ------------------------------------------------------------------

    def _load_records(self, start_date: datetime) -> List[Dict[str, Any]]:
        """
        读取时间范围内的对话记录（仅需要的列）

        Returns:
            [{"record_id", "query", "user_name", "timestamp", "metadata"}]
        """
        try:
            with self.db_manager.get_session() as session:
                rows = session.query(
                    ChatHistoryDB.record_id,
                    ChatHistoryDB.query,
                    ChatHistoryDB.user_name,
                    ChatHistoryDB.timestamp,
                    ChatHistoryDB.extra_data,
                ).filter(
                    ChatHistoryDB.timestamp >= start_date
                ).all()
                return [
                    {
                        "record_id": row.record_id,
                        "query": row.query or "",
                        "user_name": row.user_name or "",
                        "timestamp": row.timestamp,
                        "metadata": row.extra_data if isinstance(row.extra_data, dict) else {},
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error(f"读取对话记录失败: {e}", exc_info=True)
            return []

    def _load_feedbacks(
        self, start_date: datetime
    ) -> List[Dict[str, Any]]:
        """
        读取时间范围内记录关联的全部反馈（原始行，未去重）

        Returns:
            [{"record_id", "user_id", "feedback_type", "timestamp", "feedback_text", "user_name"}]
        """
        try:
            with self.db_manager.get_session() as session:
                rows = session.query(
                    FeedbackDB.record_id,
                    FeedbackDB.user_id,
                    FeedbackDB.feedback_type,
                    FeedbackDB.timestamp,
                    FeedbackDB.feedback_text,
                    FeedbackDB.user_name,
                ).join(
                    ChatHistoryDB, FeedbackDB.record_id == ChatHistoryDB.record_id
                ).filter(
                    ChatHistoryDB.timestamp >= start_date
                ).all()
                return [
                    {
                        "record_id": row.record_id,
                        "user_id": row.user_id or "",
                        "feedback_type": _feedback_type_value(row.feedback_type),
                        "timestamp": row.timestamp,
                        "feedback_text": row.feedback_text or "",
                        "user_name": row.user_name or "",
                    }
                    for row in rows
                ]
        except Exception as e:
            logger.error(f"读取反馈记录失败: {e}", exc_info=True)
            return []

    @staticmethod
    def _dedupe_feedbacks(feedbacks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        按 (record_id, user_id) 去重，保留时间最新的一条

        现场发现同一 record_id 同一用户短时间内会被保存多条点踩反馈，
        不去重会虚高点踩率。
        """
        latest: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for fb in feedbacks:
            key = (fb["record_id"], fb["user_id"])
            prev = latest.get(key)
            if prev is None or (fb["timestamp"] or datetime.min) >= (prev["timestamp"] or datetime.min):
                latest[key] = fb
        return list(latest.values())

    # ------------------------------------------------------------------
    # 1. RAG 降级到代码排查：比例与原因分布
    # ------------------------------------------------------------------

    def get_fallback_stats(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        """RAG 降级比例与原因分布"""
        rag_requests = 0
        fallback_attempted = 0
        fallback_success = 0
        outcomes: Dict[str, int] = {"success": 0, "failed": 0, "no_tools": 0, "other": 0}
        reason_counts: Dict[str, int] = {}

        for rec in records:
            metadata = rec["metadata"]
            mode = _mode_of(metadata)
            fallback_from = metadata.get("fallback_from")
            fallback_status = metadata.get("fallback")
            # 降级尝试的判定：成功路径带 fallback_from=rag；失败/no_tools 路径
            # （早期分支只写 mode=rag + fallback，未写 fallback_from）也算尝试过降级。
            is_fallback = fallback_from == "rag" or fallback_status in ("failed", "no_tools")

            if mode == "rag" or is_fallback:
                rag_requests += 1

            if not is_fallback:
                continue

            fallback_attempted += 1
            reason = str(metadata.get("reason") or "unknown")
            reason_counts[reason] = reason_counts.get(reason, 0) + 1

            if fallback_status == "failed":
                outcomes["failed"] += 1
            elif fallback_status == "no_tools":
                outcomes["no_tools"] += 1
            elif mode in ("agentic", "operations"):
                outcomes["success"] += 1
                fallback_success += 1
            else:
                outcomes["other"] += 1

        fallback_rate = round(fallback_success / rag_requests, 4) if rag_requests else 0.0
        fallback_attempt_rate = round(fallback_attempted / rag_requests, 4) if rag_requests else 0.0
        reasons = [
            {"reason": reason, "count": count}
            for reason, count in sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        return {
            "rag_requests": rag_requests,
            "fallback_attempted": fallback_attempted,
            "fallback_success": fallback_success,
            "fallback_rate": fallback_rate,
            "fallback_attempt_rate": fallback_attempt_rate,
            "outcomes": outcomes,
            "reasons": reasons,
        }

    # ------------------------------------------------------------------
    # 2. 检索 0 篇文档的问题清单（知识库盲区）
    # ------------------------------------------------------------------

    def get_zero_doc_queries(
        self, records: List[Dict[str, Any]], limit: int = 100
    ) -> Dict[str, Any]:
        """doc_count == 0 的问题聚合"""
        grouped: Dict[str, Dict[str, Any]] = {}
        total_records = 0

        for rec in records:
            metadata = rec["metadata"]
            doc_count = metadata.get("doc_count")
            if doc_count != 0:
                continue
            total_records += 1
            query = rec["query"] or "（空问题）"
            item = grouped.get(query)
            ts = rec["timestamp"]
            if item is None:
                grouped[query] = {
                    "query": query,
                    "count": 1,
                    "last_time": _fmt_time(ts),
                    "mode": _mode_of(metadata),
                    "reason": str(metadata.get("reason") or ""),
                    "_last_ts": ts,
                }
            else:
                item["count"] += 1
                if ts and (item["_last_ts"] is None or ts >= item["_last_ts"]):
                    item["last_time"] = _fmt_time(ts)
                    item["mode"] = _mode_of(metadata)
                    item["reason"] = str(metadata.get("reason") or "")
                    item["_last_ts"] = ts

        queries = sorted(grouped.values(), key=lambda x: (-x["count"], x["last_time"]), reverse=False)
        for item in queries:
            item.pop("_last_ts", None)

        return {
            "total_records": total_records,
            "distinct_queries": len(queries),
            "queries": queries[:limit],
        }

    # ------------------------------------------------------------------
    # 3. 模式点踩率对比（按 record_id + user_id 去重）
    # ------------------------------------------------------------------

    def get_mode_feedback_comparison(
        self,
        records: List[Dict[str, Any]],
        feedbacks: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        RAG 与代码排查（agentic）/运维（operations）的点踩率对比

        分母口径：
        - dislike_rate = 去重点踩数 / (去重点赞数 + 去重点踩数)
        - dislike_per_record = 去重点踩数 / 该模式记录数
        - feedback_coverage = 去重反馈数 / 该模式记录数
        """
        record_mode: Dict[str, str] = {
            rec["record_id"]: _mode_of(rec["metadata"]) for rec in records
        }
        mode_records: Dict[str, int] = {}
        for mode in record_mode.values():
            mode_records[mode] = mode_records.get(mode, 0) + 1

        # 原始点踩数（去重前），用于核对去重效果
        raw_dislikes: Dict[str, int] = {}
        for fb in feedbacks:
            if fb["feedback_type"] != "dislike":
                continue
            mode = record_mode.get(fb["record_id"], "unknown")
            raw_dislikes[mode] = raw_dislikes.get(mode, 0) + 1

        deduped = self._dedupe_feedbacks(feedbacks)
        mode_likes: Dict[str, int] = {}
        mode_dislikes: Dict[str, int] = {}
        for fb in deduped:
            mode = record_mode.get(fb["record_id"], "unknown")
            if fb["feedback_type"] == "like":
                mode_likes[mode] = mode_likes.get(mode, 0) + 1
            elif fb["feedback_type"] == "dislike":
                mode_dislikes[mode] = mode_dislikes.get(mode, 0) + 1

        modes: Dict[str, Dict[str, Any]] = {}
        for mode in sorted(set(record_mode.values()) | set(mode_likes) | set(mode_dislikes)):
            total = mode_records.get(mode, 0)
            likes = mode_likes.get(mode, 0)
            dislikes = mode_dislikes.get(mode, 0)
            fb_total = likes + dislikes
            modes[mode] = {
                "records": total,
                "unique_likes": likes,
                "unique_dislikes": dislikes,
                "raw_dislikes": raw_dislikes.get(mode, 0),
                "dislike_rate": round(dislikes / fb_total, 4) if fb_total else 0.0,
                "dislike_per_record": round(dislikes / total, 4) if total else 0.0,
                "feedback_coverage": round(fb_total / total, 4) if total else 0.0,
            }

        return {
            "modes": modes,
            "dedupe_rule": "按 record_id + user_id 去重，保留最新一条反馈",
            "raw_feedback_count": len(feedbacks),
            "deduped_feedback_count": len(deduped),
        }

    # ------------------------------------------------------------------
    # 4. AI 调用失败原因分布
    # ------------------------------------------------------------------

    def get_error_distribution(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        """metadata.error 分布（附各模式拆解）"""
        distribution: Dict[str, Dict[str, Any]] = {}
        total = 0

        for rec in records:
            metadata = rec["metadata"]
            error = metadata.get("error")
            if not error:
                continue
            total += 1
            key = str(error)
            item = distribution.get(key)
            if item is None:
                item = {"error": key, "count": 0, "by_mode": {}}
                distribution[key] = item
            item["count"] += 1
            mode = _mode_of(metadata)
            item["by_mode"][mode] = item["by_mode"].get(mode, 0) + 1

        items = sorted(distribution.values(), key=lambda x: (-x["count"], x["error"]))
        return {"total": total, "distribution": items}

    # ------------------------------------------------------------------
    # 5. 文档引用频次排行 / 从未被引用
    # ------------------------------------------------------------------

    def get_doc_reference_stats(
        self,
        records: List[Dict[str, Any]],
        catalog: Optional[List[Dict[str, Any]]] = None,
        limit: int = 20,
        never_limit: int = 200,
    ) -> Dict[str, Any]:
        """
        文档引用频次排行 + 从未被引用的文档

        Args:
            records: 时间范围内的对话记录
            catalog: 知识库全量文档清单（FeishuDocManager.get_known_doc_catalog）
            limit: 引用排行返回条数
            never_limit: 从未被引用清单返回条数
        """
        doc_stats: Dict[str, Dict[str, Any]] = {}
        records_with_docs = 0
        total_references = 0

        for rec in records:
            metadata = rec["metadata"]
            docs = metadata.get("retrieved_docs")
            if not isinstance(docs, list) or not docs:
                continue
            records_with_docs += 1
            ts = rec["timestamp"]
            seen_in_record = set()
            for raw in docs:
                if not isinstance(raw, dict):
                    continue
                key = _doc_key(raw)
                if not key:
                    continue
                total_references += 1
                item = doc_stats.get(key)
                if item is None:
                    item = {
                        "token": str(raw.get("token") or ""),
                        "title": str(raw.get("title") or ""),
                        "url": str(raw.get("url") or ""),
                        "count": 0,
                        "last_time": _fmt_time(ts),
                        "_last_ts": ts,
                    }
                    doc_stats[key] = item
                # 同一记录里重复出现只计一次引用
                if key not in seen_in_record:
                    item["count"] += 1
                    seen_in_record.add(key)
                if ts and (item["_last_ts"] is None or ts >= item["_last_ts"]):
                    item["last_time"] = _fmt_time(ts)
                    item["_last_ts"] = ts
                # 标题/链接可能先空后有值，取非空覆盖
                if not item["title"] and raw.get("title"):
                    item["title"] = str(raw.get("title"))
                if not item["url"] and raw.get("url"):
                    item["url"] = str(raw.get("url"))

        ranked = sorted(doc_stats.values(), key=lambda x: (-x["count"], x["title"]))
        for item in ranked:
            item.pop("_last_ts", None)

        result: Dict[str, Any] = {
            "records_with_docs": records_with_docs,
            "total_references": total_references,
            "top": ranked[:limit],
            "catalog_available": catalog is not None,
            "catalog_size": len(catalog) if catalog is not None else 0,
            "never_referenced": [],
            "never_referenced_count": 0,
        }

        if catalog is not None:
            referenced_tokens = set()
            referenced_keys = set()
            for key, item in doc_stats.items():
                referenced_keys.add(key)
                if item["token"]:
                    referenced_tokens.add(item["token"])

            never: List[Dict[str, Any]] = []
            for doc in catalog:
                token = str(doc.get("token") or "")
                key = _doc_key(doc)
                if not key:
                    continue
                if key in referenced_keys or (token and token in referenced_tokens):
                    continue
                never.append({
                    "token": token,
                    "title": str(doc.get("title") or ""),
                    "url": str(doc.get("url") or ""),
                })
            result["never_referenced_count"] = len(never)
            result["never_referenced"] = never[:never_limit]

        return result

    # ------------------------------------------------------------------
    # 6. 点踩关联到的文档
    # ------------------------------------------------------------------

    def get_disliked_docs(
        self,
        records: List[Dict[str, Any]],
        feedbacks: List[Dict[str, Any]],
        limit: int = 20,
        recent_limit: int = 20,
    ) -> Dict[str, Any]:
        """点踩记录关联的文档聚合（文档质量差信号）"""
        rec_map = {rec["record_id"]: rec for rec in records}
        deduped = self._dedupe_feedbacks(feedbacks)
        disliked = [fb for fb in deduped if fb["feedback_type"] == "dislike"]

        # 各文档被检索到的总次数（用于计算点踩率）
        retrieved_counts: Dict[str, int] = {}
        for rec in records:
            docs = rec["metadata"].get("retrieved_docs")
            if not isinstance(docs, list):
                continue
            seen = set()
            for raw in docs:
                if not isinstance(raw, dict):
                    continue
                key = _doc_key(raw)
                if key and key not in seen:
                    retrieved_counts[key] = retrieved_counts.get(key, 0) + 1
                    seen.add(key)

        doc_dislikes: Dict[str, Dict[str, Any]] = {}
        recent: List[Dict[str, Any]] = []

        for fb in disliked:
            rec = rec_map.get(fb["record_id"])
            if not rec:
                continue
            metadata = rec["metadata"]
            docs = metadata.get("retrieved_docs")
            docs = docs if isinstance(docs, list) else []

            docs_brief: List[Dict[str, str]] = []
            seen = set()
            for raw in docs:
                if not isinstance(raw, dict):
                    continue
                key = _doc_key(raw)
                if not key or key in seen:
                    continue
                seen.add(key)
                title = str(raw.get("title") or "")
                url = str(raw.get("url") or "")
                token = str(raw.get("token") or "")
                docs_brief.append({"token": token, "title": title, "url": url})

                item = doc_dislikes.get(key)
                if item is None:
                    item = {
                        "token": token,
                        "title": title,
                        "url": url,
                        "dislike_records": 0,
                    }
                    doc_dislikes[key] = item
                item["dislike_records"] += 1

            recent.append({
                "record_id": fb["record_id"],
                "query": rec["query"],
                "user_name": rec["user_name"] or fb["user_name"],
                "timestamp": _fmt_time(fb["timestamp"]),
                "feedback_text": fb["feedback_text"],
                "docs": docs_brief,
            })

        docs_ranked: List[Dict[str, Any]] = []
        for key, item in doc_dislikes.items():
            retrieved = retrieved_counts.get(key, 0)
            docs_ranked.append({
                **item,
                "retrieved_records": retrieved,
                "dislike_rate": round(item["dislike_records"] / retrieved, 4) if retrieved else 0.0,
            })
        docs_ranked.sort(key=lambda x: (-x["dislike_records"], -x["dislike_rate"], x["title"]))

        recent.sort(key=lambda x: x["timestamp"], reverse=True)

        return {
            "disliked_records": len(disliked),
            "docs": docs_ranked[:limit],
            "recent": recent[:recent_limit],
        }

    # ------------------------------------------------------------------
    # 汇总入口
    # ------------------------------------------------------------------

    def get_overview(
        self,
        days: int = 7,
        catalog: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        汇总 6 项知识库引用洞察

        Args:
            days: 统计最近 N 天
            catalog: 知识库全量文档清单（用于"从未被引用"），None 表示不可用

        Returns:
            包含 fallback / zero_doc / mode_feedback / errors / doc_references / disliked_docs 的字典
        """
        start_date = datetime.now() - timedelta(days=days)
        records = self._load_records(start_date)
        feedbacks = self._load_feedbacks(start_date)

        return {
            "range_days": days,
            "range_start": start_date.strftime("%Y-%m-%d %H:%M:%S"),
            "total_records": len(records),
            "fallback": self.get_fallback_stats(records),
            "zero_doc": self.get_zero_doc_queries(records),
            "mode_feedback": self.get_mode_feedback_comparison(records, feedbacks),
            "errors": self.get_error_distribution(records),
            "doc_references": self.get_doc_reference_stats(records, catalog=catalog),
            "disliked_docs": self.get_disliked_docs(records, feedbacks),
        }
