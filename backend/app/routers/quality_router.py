"""质检部工作台。任务以已交接的装配任务为准。"""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models, schemas
from ..database import get_db
from ..deps import get_current_user, require_roles
from ..menus import has_capability
from ..production_quality import current_quality_reports, lock_quality_task_on_sqlite, quality_queue_conditions
from ..utils import write_audit

router = APIRouter(prefix="/api/quality", tags=["质检部"])


_quality_role = require_roles("quality")


async def require_quality(current: models.User = Depends(get_current_user)) -> models.User:
    await _quality_role(current)
    if not has_capability(current, "quality"):
        raise HTTPException(403, "质检部菜单未开通")
    return current


class QualityReport(BaseModel):
    id: int
    name: str
    uploaded_by: int | None


class QualityRow(BaseModel):
    task_id: int
    code: str
    name: str
    assembly_done_at: datetime | None
    quality_done_at: datetime | None
    quality_done_by: str | None
    reports: list[QualityReport] = Field(default_factory=list)


@router.get("/tasks", response_model=list[QualityRow])
async def list_tasks(
    _: models.User = Depends(require_quality),
    db: AsyncSession = Depends(get_db),
):
    task = models.ProduceGroupTask
    user = models.User
    report = models.Attachment
    stmt = (
        select(task, func.coalesce(func.nullif(user.full_name, ""), user.username),
               report.id, report.name, report.uploaded_by)
        .outerjoin(user, user.id == task.quality_done_by)
        .outerjoin(report, and_(*current_quality_reports(task.id)))
        .where(*quality_queue_conditions())
        .order_by(task.done_at.desc().nullslast(), task.id.desc(), report.id)
    )
    rows: dict[int, QualityRow] = {}
    for t, inspector, report_id, name, uploader in await db.execute(stmt):
        if t.id not in rows:
            rows[t.id] = QualityRow(
                task_id=t.id, code=t.project.code, name=t.project.name,
                assembly_done_at=_as_utc(t.done_at), quality_done_at=_as_utc(t.quality_done_at),
                quality_done_by=inspector,
            )
        if report_id is not None:
            rows[t.id].reports.append(QualityReport(id=report_id, name=name, uploaded_by=uploader))
    return list(rows.values())


def _as_utc(timestamp: datetime | None) -> datetime | None:
    if timestamp is not None and timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp


class QualityDoneIn(BaseModel):
    done: bool


async def quality_task(db: AsyncSession, task_id: int | None, *, lock: bool):
    task = models.ProduceGroupTask
    stmt = select(task).where(task.id == task_id, *quality_queue_conditions())
    if lock:
        await lock_quality_task_on_sqlite(db, task_id)
        stmt = stmt.with_for_update(of=task)
    t = await db.scalar(stmt)
    if t is None:
        raise HTTPException(404, "该任务未进入质检或已撤回")
    return t


async def authorize_report(db: AsyncSession, current: models.User, task_id: int | None, *, write=False):
    await require_quality(current)
    t = await quality_task(db, task_id, lock=write)
    if write and t.quality_done_at is not None:
        raise HTTPException(409, "已完成质检，请先撤销完成再修改验收单")
    return t


@router.post("/tasks/{task_id}/done", response_model=schemas.Msg)
async def mark_done(
    task_id: int,
    data: QualityDoneIn,
    current: models.User = Depends(require_quality),
    db: AsyncSession = Depends(get_db),
):
    t = await quality_task(db, task_id, lock=True)
    if (t.quality_done_at is not None) == data.done:
        return schemas.Msg(message="质检已完成" if data.done else "该任务待质检")
    if data.done:
        report = await db.scalar(select(models.Attachment.id).where(*current_quality_reports(t.id)).limit(1))
        if report is None:
            raise HTTPException(409, "请先上传本次质检验收单，再确认质检完成")

    t.quality_done_at = datetime.now(timezone.utc) if data.done else None
    t.quality_done_by = current.id if data.done else None
    await db.commit()
    message = "已标记质检完成" if data.done else "已撤销质检完成"
    await write_audit(db, user=current, action="quality_done", target_type="produce_group_task",
                      target_id=t.id, detail=message)
    return schemas.Msg(message=message)
