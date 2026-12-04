"""装配交给质检的任务范围，供质检部、项目目录与存量迁移共用。"""
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Attachment, DeptOrder, ProduceGroupTask, Project


async def lock_quality_task_on_sqlite(db: AsyncSession, task_id: int | None):
    # SQLite 忽略 FOR UPDATE，装配撤回、修改验收单、质检完成必须在读状态前取得写锁。
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(update(ProduceGroupTask).where(ProduceGroupTask.id == task_id)
                         .values(quality_queued=ProduceGroupTask.quality_queued))


def current_quality_reports(task_id):
    """同一次装配交接的验收单；撤回装配时原件保留作历史凭证。"""
    return (Attachment.biz_type == "quality_report", Attachment.biz_id == task_id,
            Attachment.kind.is_(None))


def completed_assembly_conditions():
    task = ProduceGroupTask
    return (
        task.group == "assembly",
        task.status == "done",
        select(DeptOrder.id).where(
            DeptOrder.id == task.order_id,
            DeptOrder.dept == "produce",
            DeptOrder.status != "voided",
        ).exists(),
        select(Project.id).where(Project.id == task.project_id, Project.is_deleted.is_(False)).exists(),
    )


def quality_queue_conditions():
    return (*completed_assembly_conditions(), ProduceGroupTask.quality_queued.is_(True))
