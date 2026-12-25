"""
用户建议数据库查询模块

提供对 user_suggestions 表的查询、统计功能
支持分页、过滤、排序等操作
"""

from datetime import datetime
from typing import List, Dict, Optional
from sqlalchemy import func, desc
from loguru import logger

from ai_assistant.core.database import DatabaseManager
from ai_assistant.models.user_suggestion_db import UserSuggestionDB, SuggestionSource, SuggestionStatus


class UserSuggestionDBQuery:
    """用户建议数据库查询类"""

    def __init__(self, db_manager: DatabaseManager):
        """
        初始化查询类

        Args:
            db_manager: 数据库管理器
        """
        self.db_manager = db_manager
        logger.info("用户建议数据库查询模块初始化完成")

    def query(
        self,
        user_id: Optional[str] = None,
        source: Optional[str] = None,
        status: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> List[Dict]:
        """
        查询用户建议记录

        Args:
            user_id: 用户 ID 过滤
            source: 来源过滤（manual/scheduled）
            status: 状态过滤（pending/processed/closed）
            start_time: 开始时间（ISO 8601 格式）
            end_time: 结束时间（ISO 8601 格式）
            limit: 返回记录数上限
            offset: 偏移量（分页用）

        Returns:
            用户建议记录列表
        """
        try:
            with self.db_manager.get_session() as session:
                # 构建查询
                query_obj = session.query(UserSuggestionDB)

                # 应用过滤条件
                if user_id:
                    query_obj = query_obj.filter(UserSuggestionDB.user_id == user_id)

                # 来源过滤
                if source:
                    if source == 'manual':
                        query_obj = query_obj.filter(UserSuggestionDB.source == SuggestionSource.MANUAL)
                    elif source == 'scheduled':
                        query_obj = query_obj.filter(UserSuggestionDB.source == SuggestionSource.SCHEDULED)

                # 状态过滤
                if status:
                    if status == 'pending':
                        query_obj = query_obj.filter(UserSuggestionDB.status == SuggestionStatus.PENDING)
                    elif status == 'processed':
                        query_obj = query_obj.filter(UserSuggestionDB.status == SuggestionStatus.PROCESSED)
                    elif status == 'closed':
                        query_obj = query_obj.filter(UserSuggestionDB.status == SuggestionStatus.CLOSED)

                # 时间范围过滤
                if start_time:
                    try:
                        start_dt = datetime.fromisoformat(start_time.replace('Z', '+00:00'))
                        query_obj = query_obj.filter(UserSuggestionDB.created_at >= start_dt)
                    except ValueError:
                        logger.warning(f"无效的 start_time 格式: {start_time}")

                if end_time:
                    try:
                        end_dt = datetime.fromisoformat(end_time.replace('Z', '+00:00'))
                        query_obj = query_obj.filter(UserSuggestionDB.created_at <= end_dt)
                    except ValueError:
                        logger.warning(f"无效的 end_time 格式: {end_time}")

                # 按时间倒序排序（最新的在前）
                query_obj = query_obj.order_by(desc(UserSuggestionDB.created_at))

                # 分页
                query_obj = query_obj.limit(limit).offset(offset)

                # 执行查询
                records = query_obj.all()

                # 转换为字典列表
                result = [record.to_dict() for record in records]
                return result

        except Exception as e:
            logger.error(f"查询用户建议记录失败: {e}", exc_info=True)
            return []

    def count(
        self,
        user_id: Optional[str] = None,
        source: Optional[str] = None,
        status: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
    ) -> int:
        """
        统计符合条件的记录数

        Args:
            user_id: 用户 ID 过滤
            source: 来源过滤
            status: 状态过滤
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            记录总数
        """
        try:
            with self.db_manager.get_session() as session:
                # 构建查询
                query_obj = session.query(func.count(UserSuggestionDB.suggestion_id))

                # 应用过滤条件（与 query 方法相同）
                if user_id:
                    query_obj = query_obj.filter(UserSuggestionDB.user_id == user_id)

                if source:
                    if source == 'manual':
                        query_obj = query_obj.filter(UserSuggestionDB.source == SuggestionSource.MANUAL)
                    elif source == 'scheduled':
                        query_obj = query_obj.filter(UserSuggestionDB.source == SuggestionSource.SCHEDULED)

                if status:
                    if status == 'pending':
                        query_obj = query_obj.filter(UserSuggestionDB.status == SuggestionStatus.PENDING)
                    elif status == 'processed':
                        query_obj = query_obj.filter(UserSuggestionDB.status == SuggestionStatus.PROCESSED)
                    elif status == 'closed':
                        query_obj = query_obj.filter(UserSuggestionDB.status == SuggestionStatus.CLOSED)

                if start_time:
                    try:
                        start_dt = datetime.fromisoformat(start_time.replace('Z', '+00:00'))
                        query_obj = query_obj.filter(UserSuggestionDB.created_at >= start_dt)
                    except ValueError:
                        pass

                if end_time:
                    try:
                        end_dt = datetime.fromisoformat(end_time.replace('Z', '+00:00'))
                        query_obj = query_obj.filter(UserSuggestionDB.created_at <= end_dt)
                    except ValueError:
                        pass

                # 执行统计
                total = query_obj.scalar()
                return total or 0

        except Exception as e:
            logger.error(f"统计用户建议记录失败: {e}", exc_info=True)
            return 0

    def get_stats(
        self,
        user_id: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
    ) -> Dict:
        """
        获取用户建议统计信息（按来源和状态分组）

        Args:
            user_id: 用户 ID 过滤
            start_time: 开始时间
            end_time: 结束时间

        Returns:
            统计信息，格式: {
                "by_source": {"manual": 10, "scheduled": 5},
                "by_status": {"pending": 8, "processed": 5, "closed": 2}
            }
        """
        try:
            with self.db_manager.get_session() as session:
                # 构建基础查询
                base_query = session.query(UserSuggestionDB)

                # 应用过滤条件
                if user_id:
                    base_query = base_query.filter(UserSuggestionDB.user_id == user_id)

                if start_time:
                    try:
                        start_dt = datetime.fromisoformat(start_time.replace('Z', '+00:00'))
                        base_query = base_query.filter(UserSuggestionDB.created_at >= start_dt)
                    except ValueError:
                        pass

                if end_time:
                    try:
                        end_dt = datetime.fromisoformat(end_time.replace('Z', '+00:00'))
                        base_query = base_query.filter(UserSuggestionDB.created_at <= end_dt)
                    except ValueError:
                        pass

                # 按来源统计
                manual_count = base_query.filter(UserSuggestionDB.source == SuggestionSource.MANUAL).count()
                scheduled_count = base_query.filter(UserSuggestionDB.source == SuggestionSource.SCHEDULED).count()

                # 按状态统计
                pending_count = base_query.filter(UserSuggestionDB.status == SuggestionStatus.PENDING).count()
                processed_count = base_query.filter(UserSuggestionDB.status == SuggestionStatus.PROCESSED).count()
                closed_count = base_query.filter(UserSuggestionDB.status == SuggestionStatus.CLOSED).count()

                return {
                    "by_source": {
                        "manual": manual_count,
                        "scheduled": scheduled_count
                    },
                    "by_status": {
                        "pending": pending_count,
                        "processed": processed_count,
                        "closed": closed_count
                    }
                }

        except Exception as e:
            logger.error(f"获取用户建议统计失败: {e}", exc_info=True)
            return {
                "by_source": {"manual": 0, "scheduled": 0},
                "by_status": {"pending": 0, "processed": 0, "closed": 0}
            }

    def update_status(
        self,
        suggestion_id: str,
        status: str,
        admin_note: Optional[str] = None
    ) -> Optional[Dict]:
        """
        更新用户建议状态

        Args:
            suggestion_id: 建议 ID
            status: 新状态（pending/processed/closed）
            admin_note: 管理员备注（可选）

        Returns:
            更新后的记录字典，失败返回 None
        """
        try:
            # 验证状态值
            valid_statuses = {'pending', 'processed', 'closed'}
            if status not in valid_statuses:
                logger.warning(f"无效的状态值: {status}")
                return None

            with self.db_manager.get_session() as session:
                # 查询记录
                record = session.query(UserSuggestionDB).filter(
                    UserSuggestionDB.suggestion_id == suggestion_id
                ).first()

                if not record:
                    logger.warning(f"用户建议记录不存在: {suggestion_id}")
                    return None

                # 更新状态
                old_status = record.status.value
                if status == 'pending':
                    record.status = SuggestionStatus.PENDING
                    record.processed_at = None
                elif status == 'processed':
                    record.status = SuggestionStatus.PROCESSED
                    if not record.processed_at:
                        record.processed_at = datetime.now()
                elif status == 'closed':
                    record.status = SuggestionStatus.CLOSED
                    if not record.processed_at:
                        record.processed_at = datetime.now()

                # 更新管理员备注（如果提供）
                if admin_note is not None:
                    record.admin_note = admin_note

                # 提交由 get_session 自动完成
                logger.info(f"更新用户建议状态: {suggestion_id}, {old_status} -> {status}")
                return record.to_dict()

        except Exception as e:
            logger.error(f"更新用户建议状态失败: {suggestion_id}, 错误: {e}", exc_info=True)
            return None

    def delete(self, suggestion_id: str) -> bool:
        """
        删除用户建议记录

        Args:
            suggestion_id: 建议 ID

        Returns:
            删除成功返回 True，失败或记录不存在返回 False
        """
        try:
            with self.db_manager.get_session() as session:
                # 查询记录
                record = session.query(UserSuggestionDB).filter(
                    UserSuggestionDB.suggestion_id == suggestion_id
                ).first()

                # 记录不存在
                if not record:
                    logger.warning(f"用户建议记录不存在: {suggestion_id}")
                    return False

                # 物理删除（事务由 get_session 统一提交）
                session.delete(record)

                logger.info(f"成功删除用户建议记录: {suggestion_id}")
                return True

        except Exception as e:
            logger.error(f"删除用户建议记录失败: {suggestion_id}, 错误: {e}", exc_info=True)
            return False
